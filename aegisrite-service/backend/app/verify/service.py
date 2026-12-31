"""Fix records and verifications, as the API reads and changes them (Aegis v2 B6).

A fix record is drafted `pending` when an incident is verified. A person with an approver's role
approves it or rejects it with a reason; the decision is on the incident's timeline
(FIX_RECORD_APPROVED / FIX_RECORD_REJECTED) and in the audit ledger. Approving also pushes it to
the knowledge base (kb's `fix` records, through `KnowledgeAdmin`). When the knowledge base is
unavailable the record stays approved with `kb_pushed` false, and `retry_unpushed` (a Celery task
every minute, app.tasks.fix_records) tries again on a doubling delay (a minute, then two, up to an
hour) until it takes it; after MAX_KB_ATTEMPTS it stops and `kb_error` says why.
"""

import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import AppError
from app.knowledge.admin import KnowledgeAdmin, KnowledgeAdminError
from app.models.incident import Incident
from app.models.verification import FixRecord, IncidentVerification
from app.repositories.audit_repo import AuditRepository
from app.repositories.incident_event_repo import IncidentTimeline
from app.schemas.audit import AuditActor
from app.schemas.verification import FixRecordRead, VerificationRead
from app.services.fault_suggestions import suggest_safely
from app.verify.fix_record import CODE_FIX_RESOLUTION_TYPE

logger = logging.getLogger(__name__)

MAX_KB_ATTEMPTS = 20
RETRY_BASE_SECONDS = 60
RETRY_MAX_SECONDS = 3600
_ERROR_CHARS = 300


def verification_read(row: IncidentVerification) -> VerificationRead:
    """The verification as the API shows it. `cancelled` (a close, or a person took the incident
    over) reads as `failed` with no next step."""
    return VerificationRead.model_validate(
        {
            "state": "failed" if row.state == "cancelled" else row.state,
            "attempt": row.attempt,
            "window_seconds": row.window_seconds,
            "started_at": row.started_at,
            "ends_at": row.ends_at,
            "finished_at": row.finished_at,
            "checks": row.checks,
            "next": row.next,
        }
    )


async def latest_verification(
    session: AsyncSession, incident_id: uuid.UUID
) -> IncidentVerification | None:
    found: IncidentVerification | None = await session.scalar(
        select(IncidentVerification)
        .where(IncidentVerification.incident_id == incident_id)
        .order_by(IncidentVerification.attempt.desc())
        .limit(1)
    )
    return found


def retry_delay(attempts: int) -> timedelta:
    """How long after its `attempts`-th failed push a record waits for the next."""
    return timedelta(seconds=min(RETRY_BASE_SECONDS * 2 ** max(attempts - 1, 0), RETRY_MAX_SECONDS))


def kb_record(record: FixRecord, incident: Incident) -> dict[str, Any]:
    """The record as kb's `fix` kind takes it (services/kb parsing/records.py::FixRecord)."""
    resolved = incident.closed_at or record.drafted_at
    minutes = max(int((resolved - incident.first_seen_at).total_seconds() // 60), 0)
    found: dict[str, Any] = {
        "fix_id": record.incident_ref,
        "title": record.title,
        "product": record.product,
        "rule_id": incident.rule_id,
        "entity_id": incident.entity,
        "error_text": incident.summary,
        "root_cause": record.root_cause,
        "resolution": record.resolution,
        "resolution_type": record.resolution_type,
        "verification_outcome": record.verification_outcome,
        "opened_at": incident.first_seen_at.isoformat(),
        "resolved_at": resolved.isoformat(),
        "time_to_fix_minutes": minutes,
    }
    if record.actions:
        found["resolution"] = f"{record.resolution}\nActions: {', '.join(record.actions)}"
    return found


class FixRecordService:
    def __init__(self, session: AsyncSession, *, knowledge: KnowledgeAdmin | None = None) -> None:
        self.session = session
        self.knowledge = knowledge or KnowledgeAdmin()

    # --- reads ---

    async def list_records(
        self,
        *,
        product: str | None,
        status_filter: str | None,
        limit: int,
        offset: int,
    ) -> list[FixRecordRead]:
        stmt = select(FixRecord)
        if product:
            stmt = stmt.where(FixRecord.product == product.upper())
        if status_filter:
            stmt = stmt.where(FixRecord.status == status_filter)
        stmt = stmt.order_by(FixRecord.drafted_at.desc(), FixRecord.id).limit(limit).offset(offset)
        rows = (await self.session.execute(stmt)).scalars().all()
        return [FixRecordRead.model_validate(r) for r in rows]

    async def get(self, record_id: uuid.UUID) -> FixRecordRead:
        return FixRecordRead.model_validate(await self._record(record_id))

    async def _record(self, record_id: uuid.UUID, *, lock: bool = False) -> FixRecord:
        stmt = select(FixRecord).where(FixRecord.id == record_id)
        if lock:
            stmt = stmt.with_for_update()
        record = (await self.session.execute(stmt)).scalar_one_or_none()
        if record is None:
            raise AppError(
                status_code=status.HTTP_404_NOT_FOUND,
                code="FIX_RECORD_NOT_FOUND",
                message=f"No fix record {record_id}",
            )
        return record

    # --- a person decides ---

    async def decide(
        self, record_id: uuid.UUID, *, approve: bool, reason: str, user_email: str
    ) -> FixRecordRead:
        actor = AuditActor.user(user_email)
        record = await self._record(record_id, lock=True)
        if record.status != "pending":
            by = f" by {record.decided_by}" if record.decided_by else ""
            raise AppError(
                status_code=status.HTTP_409_CONFLICT,
                code="ALREADY_DECIDED",
                message=f"This fix record was already {record.status}{by}",
                details={"state": record.status, "decided_by": record.decided_by},
            )
        now = datetime.now(UTC)
        record.status = "approved" if approve else "rejected"
        record.decided_by = user_email
        record.decided_at = now
        record.decision_reason = reason
        event = "FIX_RECORD_APPROVED" if approve else "FIX_RECORD_REJECTED"
        data = {
            "fix_record_id": str(record.id),
            "title": record.title,
            "decided_by": user_email,
            "reason": reason,
        }
        timeline = IncidentTimeline(self.session)
        incident = await timeline.lock(record.incident_id)
        await timeline.append(record.incident_id, event, actor=actor, data=data)
        await AuditRepository(self.session).append_block(
            event,
            {"incident_key": record.incident_ref} | data,
            actor=actor,
            target_type="incident",
            target_id=str(record.incident_id),
            reason=reason,
        )
        await self.session.commit()
        if approve and incident is not None:
            await self._push(record, incident)
            # An unknown fault fixed by an action: draft the known fault that would recognise it,
            # for a person to approve. A code fix waits for its 7-day watch instead.
            if record.resolution_type != CODE_FIX_RESOLUTION_TYPE:
                await suggest_safely(
                    self.session,
                    record.incident_id,
                    source="fix_record",
                    resolution=record.resolution,
                )
            await self.session.refresh(record)
        return FixRecordRead.model_validate(record)

    # --- the knowledge base ---

    async def _push(self, record: FixRecord, incident: Incident) -> bool:
        """Push an approved record to the knowledge base. True when it took it; otherwise the
        record keeps `kb_pushed` false with the reason, for `retry_unpushed`."""
        try:
            await self.knowledge.push_fix(incident.product_id, kb_record(record, incident))
        except KnowledgeAdminError as exc:
            record.kb_attempts += 1
            record.kb_error = str(exc)[:_ERROR_CHARS]
            logger.warning(
                "Fix record %s is approved but not in the knowledge base yet (attempt %d): %s",
                record.id,
                record.kb_attempts,
                exc,
            )
            pushed = False
        else:
            record.kb_attempts += 1
            record.kb_pushed, record.kb_pushed_at, record.kb_error = True, datetime.now(UTC), None
            pushed = True
        await self.session.commit()
        return pushed


async def retry_unpushed(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    knowledge: KnowledgeAdmin | None = None,
    now: datetime | None = None,
    limit: int = 50,
) -> dict[str, int]:
    """Push the approved records the knowledge base has not taken yet, each once its delay has
    passed. Returns how many were tried and how many were taken."""
    now = now or datetime.now(UTC)
    tried = pushed = 0
    async with session_factory() as session:
        due = list(
            (
                await session.execute(
                    select(FixRecord.id)
                    .where(
                        FixRecord.status == "approved",
                        FixRecord.kb_pushed.is_(False),
                        FixRecord.kb_attempts < MAX_KB_ATTEMPTS,
                    )
                    .order_by(FixRecord.decided_at)
                    .limit(limit)
                )
            ).scalars()
        )
    for record_id in due:
        async with session_factory() as session:
            record = await session.scalar(
                select(FixRecord).where(FixRecord.id == record_id).with_for_update(skip_locked=True)
            )
            if record is None or record.kb_pushed or record.status != "approved":
                continue
            # The last try (or the approval) is `updated_at`: wait the delay after it.
            if record.kb_attempts and now < record.updated_at + retry_delay(record.kb_attempts):
                continue
            incident = await session.get(Incident, record.incident_id)
            if incident is None:
                continue
            tried += 1
            service = FixRecordService(session, knowledge=knowledge)
            if await service._push(record, incident):
                pushed += 1
    return {"tried": tried, "pushed": pushed}
