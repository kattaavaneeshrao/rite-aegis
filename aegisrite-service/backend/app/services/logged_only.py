"""Why an incident was logged only, and asking for a code fix anyway.

When Planning gives no plan (or the gate takes no action) the incident becomes LOGGED_ONLY. The
reason was recorded on the decision but never shown; `logged_only_reason` says it in a sentence.
"""

import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.models.decision import ActionDecision
from app.models.incident import Incident
from app.models.solution import IncidentSolution
from app.repositories.audit_repo import AuditRepository
from app.repositories.incident_event_repo import IncidentTimeline
from app.schemas.audit import AuditActor
from app.schemas.auth import CurrentUser
from app.sdlc.repository import SdlcRepository

REQUESTED_REASON = "code_fix_requested"
_GATE_REASONS = {
    "no_mapped_action": "no action is mapped to this fault",
    "execution_disabled": "execution is switched off in this environment",
}
_CHECK_REASONS = {
    4: "the environment is in Shadow, where nothing runs",
    9: "this fault's tier takes no automatic action",
}


def explain(decision: ActionDecision | None) -> str:
    """One sentence for why the latest proposal led to no action."""
    if decision is None:
        return "No plan was recorded for this incident."
    if decision.plan_kind == "no_plan" and (decision.no_plan_reason or "").strip():
        return f"No plan: {decision.no_plan_reason.strip().rstrip('.')}."  # type: ignore[union-attr]
    if decision.reason in _GATE_REASONS:
        return f"No automatic action: {_GATE_REASONS[decision.reason]}."
    if decision.outcome == "SHADOW":
        return "No action ran: the environment is in Shadow, where nothing runs."
    if decision.check_no in _CHECK_REASONS:
        return f"No automatic action: {_CHECK_REASONS[decision.check_no]}."
    return (
        f"No automatic action (the gate answered {decision.outcome} at check {decision.check_no})."
    )


async def latest_proposal(session: AsyncSession, incident_id: uuid.UUID) -> ActionDecision | None:
    row: ActionDecision | None = await session.scalar(
        select(ActionDecision)
        .where(ActionDecision.incident_id == incident_id, ActionDecision.phase == "proposal")
        .order_by(ActionDecision.decision_seq.desc())
        .limit(1)
    )
    return row


async def logged_only_reason(session: AsyncSession, incident: Incident) -> str | None:
    """The sentence for a LOGGED_ONLY incident; None for any other state."""
    if incident.status != "LOGGED_ONLY":
        return None
    return explain(await latest_proposal(session, incident.id))


async def request_code_fix(
    session: AsyncSession, incident_id: uuid.UUID, *, user: CurrentUser, reason: str
) -> Incident:
    """Move a LOGGED_ONLY incident onto the code-fix approval path, as if Planning had said a code
    change is needed: a proposal row (`code_change_needed`, requested by this person, who then
    cannot approve it), the incident waiting for a code fix, a timeline entry and an audit block.

    Raises:
        AppError: 404 unknown incident; 409 `NOT_LOGGED_ONLY` or `CODE_FIX_IN_PROGRESS`.
    """
    timeline = IncidentTimeline(session)
    incident = await timeline.lock(incident_id)
    if incident is None:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="INCIDENT_NOT_FOUND",
            message=f"Incident with ID {incident_id} was not found",
        )
    if incident.status != "LOGGED_ONLY":
        raise AppError(
            status_code=status.HTTP_409_CONFLICT,
            code="NOT_LOGGED_ONLY",
            message=f"Incident {incident.incident_key} was not logged only, so there is nothing "
            "to ask for",
            details={"state": incident.status},
        )
    if await SdlcRepository(session).active_for_incident(incident_id) is not None:
        raise AppError(
            status_code=status.HTTP_409_CONFLICT,
            code="CODE_FIX_IN_PROGRESS",
            message="A code fix is already in progress for this incident",
        )
    previous = await latest_proposal(session, incident_id)
    cause: str | None = await session.scalar(
        select(IncidentSolution.cause)
        .where(IncidentSolution.incident_id == incident_id, IncidentSolution.rejected.is_(False))
        .order_by(IncidentSolution.version.desc())
        .limit(1)
    )
    code_change = (
        f"A person asked for a code fix ({reason.strip()}). Diagnosis: "
        f"{(cause or incident.summary).strip()}"
    )
    seq = int(
        await session.scalar(
            select(func.coalesce(func.max(ActionDecision.decision_seq), 0)).where(
                ActionDecision.incident_id == incident_id, ActionDecision.phase == "proposal"
            )
        )
        or 0
    )
    now = datetime.now(UTC)
    row = ActionDecision(
        id=uuid.uuid4(),
        incident_id=incident_id,
        decision_seq=seq + 1,
        agent_key=previous.agent_key if previous else "planning",
        action_code=None,
        entity=incident.entity,
        phase="proposal",
        outcome="NO_ACTION",
        check_no=0,
        reason=REQUESTED_REASON,
        policy_version=previous.policy_version if previous else "manual",
        evaluated_at=now,
        latency_ms=0,
        plan_kind="code_change_needed",
        code_change=code_change,
        requested_by=user.email,
        round=(previous.round if previous else 1),
        instruction=reason,
    )
    session.add(row)
    incident.status = "AWAITING_CODE_FIX"
    data: dict[str, Any] = {
        "decision_id": str(row.id),
        "code_change": code_change,
        "reason": reason,
        "requested_by": user.email,
        "asked_anyway": True,
    }
    actor = AuditActor.user(user.email)
    await timeline.append(
        incident_id, "CODE_CHANGE_NEEDED", actor=actor, data=data, occurred_at=now
    )
    await AuditRepository(session).append_block(
        "CODE_CHANGE_NEEDED",
        {"incident_key": incident.incident_key} | data,
        actor=actor,
        target_type="incident",
        target_id=str(incident_id),
        reason=reason[:500],
    )
    await session.commit()
    return incident
