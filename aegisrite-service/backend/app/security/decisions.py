"""What people do with a security finding (story S-01): assign it, note on it, escalate it, close
it, reopen it. Each is in its history and the audit ledger. A finding only informs, so nothing
here holds or releases anything.

Who may decide: every signed-in role for now (the user's call, 18-Oct), until RBAC permissions
replace the role lists; `may_decide` is the one place that answers it.
"""

import uuid
from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.security import SEVERITIES, SecurityFinding, SecurityFindingEvent
from app.repositories.audit_repo import AuditRepository
from app.schemas.audit import AuditActor
from app.schemas.auth import CurrentUser

Action = Literal["assign", "note", "escalate", "close", "reopen"]
# These need a text: the note itself, or why.
NEEDS_TEXT = frozenset({"note", "escalate", "close", "reopen"})


class DecisionError(Exception):
    def __init__(self, code: str, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


def may_decide(user: CurrentUser) -> bool:
    """Every signed-in role, until RBAC permissions (the user's call, 18-Oct)."""
    return bool(user.email)


async def decide(
    session: AsyncSession,
    finding_id: uuid.UUID,
    action: Action,
    text: str | None,
    user: CurrentUser,
    *,
    now: datetime | None = None,
) -> SecurityFinding:
    now = now or datetime.now(UTC)
    if not may_decide(user):
        raise DecisionError("NOT_ALLOWED", "You can't decide on security findings", 403)
    finding = await session.get(SecurityFinding, finding_id, with_for_update=True)
    if finding is None:
        raise DecisionError("FINDING_NOT_FOUND", "There is no such finding", 404)
    text = (text or "").strip() or None
    if action in NEEDS_TEXT and (text is None or len(text) < 3):
        raise DecisionError("TEXT_REQUIRED", f"Say why, in 3 characters or more ({action})", 422)
    if action != "reopen" and finding.status != "open":
        raise DecisionError("FINDING_CLOSED", "The finding is closed; reopen it first")

    said = text
    if action == "assign":
        finding.assignee = said = (text or user.email)[:128]
    elif action == "escalate":
        finding.escalated = True
        rank = SEVERITIES.index(finding.severity)
        finding.severity = SEVERITIES[min(rank + 1, len(SEVERITIES) - 1)]
    elif action == "close":
        finding.status, finding.closed_at, finding.closed_by = "closed", now, user.email
        finding.close_reason = (text or "")[:500]
    elif action == "reopen":
        if finding.status != "closed":
            raise DecisionError("FINDING_OPEN", "The finding is already open")
        newer = await session.scalar(
            select(SecurityFinding.id).where(
                SecurityFinding.product == finding.product,
                SecurityFinding.environment == finding.environment,
                SecurityFinding.detection == finding.detection,
                SecurityFinding.subject == finding.subject,
                SecurityFinding.status == "open",
            )
        )
        if newer is not None:
            raise DecisionError(
                "FINDING_OPEN_AGAIN", "A newer finding about the same thing is open; use that one"
            )
        finding.status, finding.closed_at, finding.closed_by, finding.close_reason = (
            "open",
            None,
            None,
            None,
        )
    finding.updated_at = now
    seq = (
        await session.scalar(
            select(func.coalesce(func.max(SecurityFindingEvent.seq), 0)).where(
                SecurityFindingEvent.finding_id == finding.id
            )
        )
        or 0
    ) + 1
    kind = {"assign": "assigned", "note": "note", "escalate": "escalated", "close": "closed"}.get(
        action, "reopened"
    )
    session.add(
        SecurityFindingEvent(
            finding_id=finding.id,
            seq=seq,
            kind=kind,
            actor=user.email,
            text=said[:1000] if said else None,
            at=now,
        )
    )
    await AuditRepository(session).append_block(
        "SECURITY_FINDING_DECIDED",
        {"action": action, "severity": finding.severity, "status": finding.status},
        actor=AuditActor.user(user.email),
        target_type="security_finding",
        target_id=str(finding.id),
        # A note's own text stays in the finding's history; the ledger records that one was made.
        reason=(f"{action}: note added" if action == "note" else f"{action}: {said or ''}")[:500],
    )
    return finding
