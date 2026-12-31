"""Sending an approved code fix to the SDLC Service, with retries (Aegis v2 Phase 6).

The approval commits a `SUBMITTING` work item (app.sdlc.approvals). `Submitter.attempt` sends it
once: `POST /v1/work-items` with its Idempotency-Key and the exact stored body, so a retry after a
lost answer finds the same work item (the service answers 200 with it). The API tries once at
once; whatever is still `SUBMITTING` is tried again by a Celery task every 30 seconds
(app.tasks.sdlc) when its time has come: 30 s after the first failure, doubling, at most 30
minutes apart, `SDLC_SUBMIT_MAX_ATTEMPTS` tries in all. A refusal that retrying cannot change (a
rejected signature, an unknown client, a body the service will not take) ends it at once. Either
way the end is `SUBMIT_FAILED` with the reason on the incident's timeline, in the audit ledger and
as a notification, and a person can approve again.

The row's `next_attempt_at` is also a lease: a send in progress holds it for a minute, so two
workers never send the same work item at the same moment (and the idempotency key makes the rare
double send harmless).
"""

import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.models.sdlc import RECEIVED, SUBMIT_FAILED, SUBMITTING, SdlcWorkItem
from app.repositories.audit_repo import AuditRepository
from app.repositories.incident_event_repo import IncidentTimeline
from app.schemas.audit import AuditActor
from app.sdlc.client import SdlcClient, SdlcError, SdlcReply, canonical_body

logger = logging.getLogger(__name__)

BASE_DELAY_SECONDS = 30
MAX_DELAY_SECONDS = 1800
LEASE = timedelta(seconds=60)
SWEEP_BATCH = 20
SDLC_ACTOR = AuditActor.system("sdlc")

SUBMITTED = "submitted"
RETRY = "retry"
FAILED = "failed"
SKIPPED = "skipped"


def retry_delay(attempts: int) -> timedelta:
    """How long after its `attempts`-th failed send a work item waits for the next."""
    return timedelta(seconds=min(BASE_DELAY_SECONDS * 2 ** max(attempts - 1, 0), MAX_DELAY_SECONDS))


class Submitter:
    """Sends `SUBMITTING` work items.

    Args:
        session_factory: Session factory (each step has its own transaction).
        client: The SDLC Service client.
        max_attempts: Tries in all; defaults to SDLC_SUBMIT_MAX_ATTEMPTS.
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        client: SdlcClient,
        *,
        max_attempts: int | None = None,
    ) -> None:
        self._factory = session_factory
        self._client = client
        self._max_attempts = max_attempts or settings.sdlc_submit_max_attempts

    async def attempt(self, item_id: uuid.UUID, *, now: datetime | None = None) -> str:
        """Try once to send a work item that is due. Never raises for the service: a failure is
        recorded on the row. Returns `submitted`, `retry`, `failed` or `skipped` (not due, not
        `SUBMITTING` any more, or another worker has it)."""
        moment = now or datetime.now(UTC)
        async with self._factory() as session:
            row = await session.scalar(
                select(SdlcWorkItem)
                .where(
                    SdlcWorkItem.id == item_id,
                    SdlcWorkItem.status == SUBMITTING,
                    SdlcWorkItem.next_attempt_at <= moment,
                )
                .with_for_update(skip_locked=True)
            )
            if row is None:
                return SKIPPED
            body, key = canonical_body(row.request), row.idempotency_key
            row.next_attempt_at = moment + LEASE
            await session.commit()
        try:
            reply = await self._client.submit_work_item(body, key)
        except SdlcError as exc:
            return await self._failed(item_id, exc, moment)
        return await self._sent(item_id, reply, moment)

    async def sweep(self, *, now: datetime | None = None) -> dict[str, int]:
        """Send every work item that is due. Returns how many ended each way."""
        moment = now or datetime.now(UTC)
        async with self._factory() as session:
            due = (
                await session.scalars(
                    select(SdlcWorkItem.id)
                    .where(
                        SdlcWorkItem.status == SUBMITTING, SdlcWorkItem.next_attempt_at <= moment
                    )
                    .order_by(SdlcWorkItem.next_attempt_at)
                    .limit(SWEEP_BATCH)
                )
            ).all()
        counts = {SUBMITTED: 0, RETRY: 0, FAILED: 0, SKIPPED: 0}
        for item_id in due:
            try:
                counts[await self.attempt(item_id, now=moment)] += 1
            except Exception:  # one work item's trouble (a database error) stops no other
                logger.exception("SDLC: could not send work item %s", item_id)
        return counts

    # --- what a send led to ---

    async def _locked(self, session: AsyncSession, item_id: uuid.UUID) -> SdlcWorkItem | None:
        """The work item, locked after its incident (the order every writer takes)."""
        incident_id = await session.scalar(
            select(SdlcWorkItem.incident_id).where(SdlcWorkItem.id == item_id)
        )
        if incident_id is None:
            return None
        await IncidentTimeline(session).lock(incident_id)
        found: SdlcWorkItem | None = await session.scalar(
            select(SdlcWorkItem)
            .where(SdlcWorkItem.id == item_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return found

    async def _sent(self, item_id: uuid.UUID, reply: SdlcReply, now: datetime) -> str:
        data: Any = reply.data
        work_item_id = data.get("id") if isinstance(data, dict) else None
        if not isinstance(work_item_id, str) or not work_item_id:
            return await self._failed(
                item_id,
                SdlcError(
                    status_code=502,
                    code="sdlc_bad_response",
                    message="The SDLC Service answered without a work item id",
                    retryable=False,
                ),
                now,
            )
        async with self._factory() as session:
            row = await self._locked(session, item_id)
            if row is None:
                return SKIPPED
            row.attempts += 1
            row.last_error, row.next_attempt_at, row.submitted_at = None, None, now
            if row.work_item_id is None:
                row.work_item_id = work_item_id
            if row.status == SUBMITTING:
                # An event can have moved it on before this answer was recorded.
                row.status = RECEIVED
            payload = {
                "approval_id": str(row.approval_id),
                "work_item_id": row.work_item_id,
                "attempts": row.attempts,
                # 200: the service had stored the same request before (a retry after a lost answer).
                "already_stored": reply.status_code == 200,
            }
            await IncidentTimeline(session).append(
                row.incident_id, "CODE_FIX_SUBMITTED", actor=SDLC_ACTOR, data=payload
            )
            await AuditRepository(session).append_block(
                "CODE_FIX_SUBMITTED",
                payload,
                actor=SDLC_ACTOR,
                target_type="incident",
                target_id=str(row.incident_id),
                reason="The approved code fix was sent to the SDLC Service",
            )
            await session.commit()
        return SUBMITTED

    async def _failed(self, item_id: uuid.UUID, error: SdlcError, now: datetime) -> str:
        async with self._factory() as session:
            row = await self._locked(session, item_id)
            if row is None:
                return SKIPPED
            row.attempts += 1
            row.last_error = f"{error.code}: {error.message}"[:300]
            attempts, why = row.attempts, row.last_error
            if row.status != SUBMITTING:
                row.next_attempt_at = None
                await session.commit()
                return SKIPPED
            if not error.retryable or row.attempts >= self._max_attempts:
                row.status, row.next_attempt_at = SUBMIT_FAILED, None
                end = {
                    "approval_id": str(row.approval_id),
                    "attempts": row.attempts,
                    "error": row.last_error,
                    "retryable": error.retryable,
                    "reason": "The code fix could not be sent to the SDLC Service; approve it "
                    "again once that is fixed",
                }
                await IncidentTimeline(session).append(
                    row.incident_id, "CODE_FIX_SUBMIT_FAILED", actor=SDLC_ACTOR, data=end
                )
                await AuditRepository(session).append_block(
                    "CODE_FIX_SUBMIT_FAILED",
                    end,
                    actor=SDLC_ACTOR,
                    target_type="incident",
                    target_id=str(row.incident_id),
                    reason=str(end["reason"]),
                )
                outcome = FAILED
            else:
                row.next_attempt_at = now + retry_delay(row.attempts)
                outcome = RETRY
            await session.commit()
        logger.warning("SDLC: work item %s not sent (attempt %d): %s", item_id, attempts, why)
        return outcome
