"""Muting an error pattern a person decided is noise (how error trackers handle noise).

A new error type opens an incident on first sight. When a person decides its pattern is normal
for the application, they mute it, from its incident or from Log Patterns: the pattern is still
counted in Log Patterns, but never opens an incident again until someone unmutes it. The signals
service reloads the muted patterns as it refreshes its sources. Every change is audited.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.detection import DetectionCandidate
from app.models.incident import Incident
from app.models.incident_event import IncidentEvent
from app.models.signal_state import LogTemplate
from app.repositories.audit_repo import AuditRepository
from app.schemas.audit import AuditActor

# Timeline entries that name the candidates an incident was raised or grouped from.
DETECTION_EVENTS = ("DETECTED", "DETECTION_GROUPED")


@dataclass(frozen=True, slots=True)
class PatternKey:
    product: str
    environment: str
    component: str
    template_id: str


class PatternNotFoundError(Exception):
    """Aegis has never seen this pattern."""


async def incident_patterns(session: AsyncSession, incident: Incident) -> list[PatternKey]:
    """The error patterns an incident was raised from: its new error types' templates, in the
    order they were seen."""
    events = await session.execute(
        select(IncidentEvent).where(
            IncidentEvent.incident_id == incident.id, IncidentEvent.type.in_(DETECTION_EVENTS)
        )
    )
    ids: list[str] = []
    for event in events.scalars():
        found = event.data.get("candidate_ids") if isinstance(event.data, dict) else None
        if isinstance(found, list):
            ids += [str(i) for i in found if isinstance(i, str)]
    if not ids:
        return []
    candidates = await session.execute(
        select(DetectionCandidate)
        .where(DetectionCandidate.id.in_(ids), DetectionCandidate.kind == "new_error_type")
        .order_by(DetectionCandidate.first_seen)
    )
    keys: dict[PatternKey, None] = {}
    for c in candidates.scalars():
        details = c.body.get("details") if isinstance(c.body, dict) else None
        tid = details.get("template_id") if isinstance(details, dict) else None
        if isinstance(tid, str) and c.component:
            keys[PatternKey(c.product, c.environment, c.component, tid)] = None
    return list(keys)


async def _template(session: AsyncSession, key: PatternKey) -> LogTemplate:
    found = await session.scalar(
        select(LogTemplate).where(
            LogTemplate.product == key.product,
            LogTemplate.environment == key.environment,
            LogTemplate.component == key.component,
            LogTemplate.template_id == key.template_id,
        )
    )
    if found is None:
        raise PatternNotFoundError(
            f"Aegis has not seen pattern {key.template_id} on {key.component}"
        )
    return found


async def set_muted(
    session: AsyncSession,
    key: PatternKey,
    muted: bool,
    *,
    actor: str,
    reason: str,
    now: datetime,
    incident_id: uuid.UUID | None = None,
) -> LogTemplate:
    """Mute or unmute one pattern; audited. Nothing changes (or is audited) when it already is.
    The caller commits."""
    row = await _template(session, key)
    if (row.muted_at is not None) == muted:
        return row
    row.muted_at, row.muted_by, row.muted_reason = (now, actor, reason) if muted else (None,) * 3
    block: dict[str, object] = {
        "product": key.product,
        "environment": key.environment,
        "component": key.component,
        "template_id": key.template_id,
        "template": row.template,
    }
    if incident_id is not None:
        block["incident_id"] = str(incident_id)
    await AuditRepository(session).append_block(
        "ERROR_PATTERN_MUTED" if muted else "ERROR_PATTERN_UNMUTED",
        block,
        actor=AuditActor.user(actor),
        target_type="log_template",
        target_id=f"{key.product}/{key.environment}/{key.component}/{key.template_id}",
        reason=reason,
    )
    await session.flush()
    return row


async def muted_patterns(session: AsyncSession) -> set[tuple[str, str, str, str]]:
    """Every muted pattern, as the signals service keys templates."""
    rows = await session.execute(
        select(
            LogTemplate.product,
            LogTemplate.environment,
            LogTemplate.component,
            LogTemplate.template_id,
        ).where(LogTemplate.muted_at.is_not(None))
    )
    return {(p, e, c, t) for p, e, c, t in rows.tuples()}
