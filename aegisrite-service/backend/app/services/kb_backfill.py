"""Writing the past resolved and closed incidents into the knowledge base.

The 7-day watch (`app.sdlc.watch_activities`) and "Confirm resolved" (`app.sdlc.environment_kb`)
write an incident's fix to the knowledge base as it ends. Incidents that ended before that existed
are not there. This writes them through the same path (`KnowledgeAdmin.push_fix`, kb's `fix`
kind), with the diagnosis, the cause, the fix or action taken and the pull request link if any.

- Idempotent: an incident is written once. A `kb_backfill_markers` row records it, and an incident
  the watch or the verify path already wrote (`sdlc_watches.kb_written_at`, an approved and pushed
  fix record) is marked and skipped.
- Batch-limited: at most `limit` incidents per run, oldest first; run it again for the next batch.
- Dry run: nothing is sent or marked; the result says what would be written.
- Audited: one KB_BACKFILL_RUN block per run, dry runs included.
- Dismissed, migrated and rejected incidents are not fixes and are left out; an incident with no
  diagnosis, action or pull request has nothing to write: it is marked and reported, not written.
- If the knowledge base refuses a record or cannot be reached, the run stops there; what was
  written stays written.
"""

import logging
import uuid
from dataclasses import dataclass, field
from typing import Any

from aegis_redaction import Redactor
from sqlalchemy import Select, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.knowledge.admin import KnowledgeAdmin, KnowledgeAdminError
from app.models.action_run import ActionRun
from app.models.incident import TERMINAL_STATES, Incident
from app.models.kb_backfill import KbBackfillMarker
from app.models.sdlc import SdlcWatch, SdlcWorkItem
from app.models.solution import IncidentSolution
from app.models.verification import FixRecord
from app.repositories.audit_repo import AuditRepository
from app.schemas.audit import AuditActor

logger = logging.getLogger(__name__)

DEFAULT_LIMIT = 50
MAX_LIMIT = 500
# Ended without a fix: nothing to learn from.
NOT_FIXES = ("dismissed", "migrated", "approval_rejected")
_AUDIT_KEYS = 50


@dataclass
class BackfillResult:
    dry_run: bool
    limit: int
    written: list[str] = field(default_factory=list)  # incident keys written (or to be)
    skipped_no_detail: list[str] = field(default_factory=list)
    already_in_kb: int = 0
    failed: list[str] = field(default_factory=list)
    error: str | None = None
    # Incidents still to consider after this run.
    remaining: int = 0


def fix_id_of(incident: Incident) -> str:
    return f"{incident.incident_key}:backfill"


def _candidates(product: str | None) -> Select[tuple[Incident]]:
    query = (
        select(Incident)
        .outerjoin(KbBackfillMarker, KbBackfillMarker.incident_id == Incident.id)
        .where(
            Incident.status.in_(TERMINAL_STATES),
            KbBackfillMarker.incident_id.is_(None),
            or_(Incident.close_reason.is_(None), Incident.close_reason.not_in(NOT_FIXES)),
        )
    )
    return query.where(Incident.product == product) if product else query


async def _already_in_kb(session: AsyncSession, incident_id: uuid.UUID) -> bool:
    watch = await session.scalar(
        select(SdlcWatch.id).where(
            SdlcWatch.incident_id == incident_id, SdlcWatch.kb_written_at.is_not(None)
        )
    )
    if watch is not None:
        return True
    fix = await session.scalar(
        select(FixRecord.id).where(
            FixRecord.incident_id == incident_id,
            FixRecord.status == "approved",
            FixRecord.kb_pushed.is_(True),
        )
    )
    return fix is not None


async def build_record(session: AsyncSession, incident: Incident) -> dict[str, Any] | None:
    """The incident as kb's `fix` record; None when it has no diagnosis, action or pull request."""
    redact = Redactor().redact_text
    solution = (
        await session.scalars(
            select(IncidentSolution)
            .where(
                IncidentSolution.incident_id == incident.id, IncidentSolution.rejected.is_(False)
            )
            .order_by(IncidentSolution.version.desc())
        )
    ).first()
    actions = (
        await session.scalars(
            select(ActionRun)
            .where(ActionRun.incident_id == incident.id)
            .order_by(ActionRun.attempt, ActionRun.step)
        )
    ).all()
    pr_url = await session.scalar(
        select(SdlcWatch.pr_url)
        .where(SdlcWatch.incident_id == incident.id, SdlcWatch.pr_url.is_not(None))
        .order_by(SdlcWatch.started_at.desc())
    ) or await session.scalar(
        select(SdlcWorkItem.mr_url)
        .where(SdlcWorkItem.incident_id == incident.id, SdlcWorkItem.mr_url.is_not(None))
        .order_by(SdlcWorkItem.created_at.desc())
    )
    if solution is None and not actions and not pr_url:
        return None

    cause = (solution.cause if solution else None) or incident.reasoning or incident.title
    parts = [f"Problem: {incident.title}. {incident.summary}".strip()]
    if solution is not None and solution.steps:
        parts.append("Diagnosis steps: " + "; ".join(str(s) for s in solution.steps[:8]))
    if actions:
        taken = ", ".join(f"{a.action_code} ({a.status})" for a in actions[:12])
        parts.append(f"Actions taken: {taken}")
    if pr_url:
        parts.append(f"Code fix, pull request: {pr_url}")
    if not actions and not pr_url:
        parts.append("Fixed by hand; no automated action or code change is recorded.")
    if incident.close_reason:
        parts.append(f"Ended as: {incident.close_reason}")
    ended = incident.closed_at or incident.last_seen_at
    record: dict[str, Any] = {
        "fix_id": fix_id_of(incident),
        "title": incident.title[:200],
        "product": incident.product,
        "rule_id": incident.rule_id,
        "entity_id": incident.entity,
        "error_text": incident.summary,
        "root_cause": redact(cause),
        "resolution": redact("\n".join(parts)),
        "resolution_type": "code_fix" if pr_url else ("action" if actions else "manual"),
        "verification_outcome": "verified",
        "opened_at": incident.first_seen_at.isoformat(),
        "resolved_at": ended.isoformat(),
        "time_to_fix_minutes": max(int((ended - incident.first_seen_at).total_seconds() // 60), 0),
    }
    if pr_url:
        record["mr"] = pr_url
    return record


async def backfill(
    session: AsyncSession,
    knowledge: KnowledgeAdmin,
    *,
    actor: AuditActor,
    reason: str,
    limit: int = DEFAULT_LIMIT,
    dry_run: bool = False,
    product: str | None = None,
) -> BackfillResult:
    """Write up to `limit` not-yet-written resolved or closed incidents, oldest first. It commits
    its markers and its audit block itself."""
    limit = max(1, min(limit, MAX_LIMIT))
    result = BackfillResult(dry_run=dry_run, limit=limit)
    ordered = _candidates(product).order_by(Incident.first_seen_at, Incident.id)
    # Scan past `limit`: incidents the watch already wrote, or with no detail, do not count.
    for incident in (await session.scalars(ordered.limit(limit * 4))).all():
        if len(result.written) >= limit:
            break
        if await _already_in_kb(session, incident.id):
            result.already_in_kb += 1
            if not dry_run:
                session.add(
                    KbBackfillMarker(
                        incident_id=incident.id,
                        fix_id=fix_id_of(incident),
                        written_by="written earlier by the watch or Verify",
                    )
                )
            continue
        record = await build_record(session, incident)
        if record is None:
            result.skipped_no_detail.append(incident.incident_key)
            if not dry_run:
                # marked too, so the next batch moves on instead of meeting it again
                session.add(
                    KbBackfillMarker(
                        incident_id=incident.id,
                        fix_id="(nothing to write)",
                        written_by=actor.name[:128],
                    )
                )
            continue
        if dry_run:
            result.written.append(incident.incident_key)
            continue
        try:
            await knowledge.push_fix(incident.product_id, record)
        except KnowledgeAdminError as exc:
            logger.warning("Backfill stopped at %s: %s", incident.incident_key, exc)
            result.failed.append(incident.incident_key)
            result.error = str(exc)
            break
        session.add(
            KbBackfillMarker(
                incident_id=incident.id, fix_id=record["fix_id"], written_by=actor.name[:128]
            )
        )
        await session.commit()
        result.written.append(incident.incident_key)
    await session.commit()  # the markers of incidents the watch had written
    left = await session.scalar(select(func.count()).select_from(_candidates(product).subquery()))
    result.remaining = int(left or 0)
    await AuditRepository(session).append_block(
        "KB_BACKFILL_RUN",
        {
            "dry_run": dry_run,
            "limit": limit,
            "product": product,
            "written": len(result.written),
            "skipped_no_detail": len(result.skipped_no_detail),
            "already_in_kb": result.already_in_kb,
            "failed": len(result.failed),
            "incidents": result.written[:_AUDIT_KEYS],
        },
        actor=actor,
        target_type="knowledge_base",
        target_id=product or "all",
        reason=reason,
    )
    await session.commit()
    return result
