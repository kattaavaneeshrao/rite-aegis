"""Thumbs up or down on what the agents produce, and the Accuracy view built from them."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_db, require_any_role
from app.core.agent_keys import DIAGNOSE, PLANNING, SDLC_CODER, SDLC_REVIEWER
from app.core.errors import HTTP_422, AppError
from app.models.agent import Agent
from app.models.ai_feedback import AiFeedback
from app.models.incident import Incident
from app.models.sdlc import SdlcWorkItem
from app.repositories.audit_repo import AuditRepository
from app.repositories.incident_repo import IncidentRepository
from app.schemas.ai_feedback import (
    AccuracyWindow,
    AgentAccuracy,
    AiFeedbackIn,
    AiFeedbackRead,
    ThumbsDown,
)
from app.schemas.audit import AuditActor
from app.schemas.auth import CurrentUser
from app.schemas.common import APIResponse
from app.solution.feedback import FeedbackError, record_feedback

router = APIRouter(tags=["ai-feedback"], dependencies=[Depends(get_current_user)])

Session = Annotated[AsyncSession, Depends(get_db)]
Reader = Depends(require_any_role("Admin", "Operator", "OnCall", "SecOps"))


async def _incident_or_404(session: AsyncSession, incident_id: uuid.UUID) -> Incident:
    incident = await IncidentRepository(session).get_by_id(incident_id)
    if incident is None:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="INCIDENT_NOT_FOUND",
            message=f"Incident with ID {incident_id} was not found",
        )
    return incident


async def _agent_for(session: AsyncSession, incident: Incident, subject: str) -> str:
    if subject == "diagnosis":
        return DIAGNOSE
    if subject == "code_review":
        return SDLC_REVIEWER
    # The fix: a code change was the coder's, anything else the Planning agent's plan.
    coded = (
        await session.execute(
            select(SdlcWorkItem.id).where(SdlcWorkItem.incident_id == incident.id).limit(1)
        )
    ).first()
    return SDLC_CODER if coded else PLANNING


@router.post(
    "/incidents/{incident_id}/ai-feedback",
    response_model=APIResponse[AiFeedbackRead],
    status_code=status.HTTP_201_CREATED,
)
async def give_ai_feedback(
    incident_id: uuid.UUID,
    body: AiFeedbackIn,
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
    session: Session,
) -> APIResponse[AiFeedbackRead]:
    """Thumbs up or down on the diagnosis, the fix or the code review. Any role may give it.
    A thumb on the diagnosis is also kept as Accept or Reject of that version, so the solution
    evaluation set still gets it."""
    incident = await _incident_or_404(session, incident_id)
    reason = (body.reason or "").strip() or None
    actor = AuditActor.user(current_user.email)
    agent_key = await _agent_for(session, incident, body.subject)
    if body.subject == "diagnosis":
        if body.ref is None or not body.ref.isdigit():
            raise AppError(
                status_code=HTTP_422,
                code="INVALID_FEEDBACK",
                message="A thumb on the diagnosis names its version",
            )
        try:
            # Also writes the SOLUTION_FEEDBACK audit block, and commits.
            await record_feedback(
                session,
                incident,
                version=int(body.ref),
                verdict="accept" if body.verdict == "up" else "reject",
                edited_text=None,
                note=reason,
                expected_plan=None,
                actor=actor,
            )
        except LookupError as exc:
            raise AppError(
                status_code=status.HTTP_404_NOT_FOUND, code="SOLUTION_NOT_FOUND", message=str(exc)
            ) from exc
        except FeedbackError as exc:  # pragma: no cover - only for an edit or an expected plan
            raise AppError(status_code=HTTP_422, code="INVALID_FEEDBACK", message=str(exc)) from exc
    row = AiFeedback(
        id=uuid.uuid4(),
        incident_id=incident.id,
        subject=body.subject,
        agent_key=agent_key,
        ref=body.ref,
        verdict=body.verdict,
        reason=reason,
        given_by=actor.name,
        given_at=datetime.now(UTC),
    )
    session.add(row)
    if body.subject != "diagnosis":
        await AuditRepository(session).append_block(
            "AI_FEEDBACK",
            {"subject": body.subject, "verdict": body.verdict, "agent": agent_key, "ref": body.ref},
            actor=actor,
            target_type="incident",
            target_id=str(incident.id),
            reason=reason,
        )
    await session.commit()
    return APIResponse(success=True, data=AiFeedbackRead.model_validate(row))


@router.get(
    "/incidents/{incident_id}/ai-feedback", response_model=APIResponse[list[AiFeedbackRead]]
)
async def list_ai_feedback(
    incident_id: uuid.UUID, session: Session
) -> APIResponse[list[AiFeedbackRead]]:
    """Every thumb given on the incident, oldest first."""
    await _incident_or_404(session, incident_id)
    rows = await session.execute(
        select(AiFeedback)
        .where(AiFeedback.incident_id == incident_id)
        .order_by(AiFeedback.given_at)
    )
    return APIResponse(
        success=True, data=[AiFeedbackRead.model_validate(r) for r in rows.scalars()]
    )


def _window(rows: list[AiFeedback], since: datetime) -> AccuracyWindow:
    inside = [r for r in rows if r.given_at >= since]
    up = sum(1 for r in inside if r.verdict == "up")
    down = len(inside) - up
    percent = round(100 * up / len(inside), 1) if inside else None
    return AccuracyWindow(up=up, down=down, percent_up=percent)


@router.get(
    "/feedback/accuracy", response_model=APIResponse[list[AgentAccuracy]], dependencies=[Reader]
)
async def feedback_accuracy(session: Session) -> APIResponse[list[AgentAccuracy]]:
    """Per agent, the share of thumbs up over the last 30 and 90 days, and the latest reasons
    people gave for a thumbs down. Where one person gave several on the same thing, only their
    latest counts."""
    now = datetime.now(UTC)
    since90 = now - timedelta(days=90)
    since30 = now - timedelta(days=30)
    rows = (
        (
            await session.execute(
                select(AiFeedback)
                .where(AiFeedback.given_at >= since90)
                .order_by(AiFeedback.given_at)
            )
        )
        .scalars()
        .all()
    )
    latest: dict[tuple[str, uuid.UUID, str, str | None, str], AiFeedback] = {}
    for r in rows:  # oldest first, so a later thumb replaces an earlier one
        latest[(r.agent_key, r.incident_id, r.subject, r.ref, r.given_by)] = r
    by_agent: dict[str, list[AiFeedback]] = {}
    for r in latest.values():
        by_agent.setdefault(r.agent_key, []).append(r)
    names = {
        a.key: a.name
        for a in (await session.execute(select(Agent).where(Agent.key.in_(by_agent)))).scalars()
    }
    out: list[AgentAccuracy] = []
    for key in sorted(by_agent):
        mine = by_agent[key]
        downs = sorted(
            (r for r in mine if r.verdict == "down" and r.reason),
            key=lambda r: r.given_at,
            reverse=True,
        )[:5]
        out.append(
            AgentAccuracy(
                agent_key=key,
                name=names.get(key, key),
                days_30=_window(mine, since30),
                days_90=_window(mine, since90),
                latest_down=[
                    ThumbsDown(
                        reason=r.reason or "",
                        given_by=r.given_by,
                        given_at=r.given_at,
                        incident_id=r.incident_id,
                        subject=r.subject,  # type: ignore[arg-type]
                    )
                    for r in downs
                ],
            )
        )
    return APIResponse(success=True, data=out)
