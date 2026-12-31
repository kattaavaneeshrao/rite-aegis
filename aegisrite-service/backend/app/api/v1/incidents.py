import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from aegis_redaction import Redactor
from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    ChatStarter,
    get_chat_starter,
    get_current_user,
    get_db,
    require_any_role,
)
from app.core.config import settings
from app.core.errors import HTTP_422, AppError
from app.knowledge.fallback import past_incidents_from_database
from app.models.incident import Incident
from app.models.solution import IncidentSolution, SolutionFeedback, SolutionMessage
from app.repositories.audit_repo import AuditRepository
from app.repositories.incident_event_repo import IncidentTimeline
from app.repositories.incident_repo import IncidentFilters, IncidentRepository
from app.schemas.approval import ActionRunRead, ApprovalRead
from app.schemas.audit import AuditActor, AuditBlockRead
from app.schemas.auth import CurrentUser
from app.schemas.common import APIResponse
from app.schemas.incident import (
    CategoriseIn,
    CloseAccepted,
    CloseIncidentIn,
    ConfirmIncidentIn,
    DecisionRead,
    DetectionAccepted,
    DetectionEventIn,
    DismissIncidentIn,
    IncidentEventRead,
    IncidentListItem,
    IncidentRead,
    ManualAccepted,
    ManualIn,
    MutedErrorsRead,
    MutedPatternRead,
    MuteErrorsIn,
    PlanRoundRead,
    ProposalAccepted,
    ReproposeIn,
    ResolutionRead,
    StormMemberRead,
    SuspectedAccepted,
)
from app.schemas.solution import (
    ChatMessageIn,
    ProposeSolutionAccepted,
    ProposeSolutionIn,
    SimilarIncidentRead,
    SimilarIncidentsRead,
    SolutionFeedbackIn,
    SolutionFeedbackRead,
    SolutionMessageRead,
    SolutionRead,
)
from app.schemas.usage import IncidentUsageRead
from app.schemas.verification import VerificationRead
from app.services.approval_service import ApprovalService
from app.services.error_patterns import PatternNotFoundError, incident_patterns, set_muted
from app.services.incident_control import (
    request_close,
    request_confirm,
    request_dismiss,
    request_do_it_myself,
    request_manual_done,
    request_new_proposal,
    request_solution_plan,
)
from app.services.incident_service import IncidentService
from app.services.llm_usage import incident_usage
from app.services.logged_only import logged_only_reason
from app.services.platform_rules import STORM, UNCLASSIFIED
from app.services.resolution_service import ResolutionService
from app.solution.activities import DIAGNOSE_ACTOR
from app.solution.chat import next_seq
from app.solution.feedback import FeedbackError, record_feedback
from app.solution.types import ChatTurnRequest
from app.verify.service import latest_verification, verification_read
from app.workflows import lifecycle

router = APIRouter(
    prefix="/incidents",
    tags=["incidents"],
    dependencies=[Depends(get_current_user)],
)

Session = Annotated[AsyncSession, Depends(get_db)]
# Only Admins and Operators raise, close or categorise incidents (BR-AUTH-03).
Operator = Annotated[CurrentUser, Depends(require_any_role("Admin", "Operator"))]


async def _incident_or_404(session: AsyncSession, incident_id: uuid.UUID) -> Incident:
    incident = await IncidentRepository(session).get_by_id(incident_id)
    if incident is None:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="INCIDENT_NOT_FOUND",
            message=f"Incident with ID {incident_id} was not found",
        )
    return incident


@router.get("", response_model=APIResponse[list[IncidentListItem]])
async def list_incidents(
    session: Session,
    product: str | None = Query(default=None),
    environment: str | None = Query(default=None),
    scope: Literal["environment", "all"] = Query(default="all"),
    state: Literal["open", "suspected", "closed", "watching", "all"] = Query(default="all"),
    priority: str | None = Query(default=None),
    tier: str | None = Query(default=None),
    rule_id: str | None = Query(default=None),
    owner: str | None = Query(default=None),
    review: Literal["needs_review"] | None = Query(default=None),
    group: Literal["none", "storm"] = Query(default="none"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> APIResponse[list[IncidentListItem]]:
    """Incidents, highest priority then newest first, with the filters of BR-INC-02."""
    filters = IncidentFilters(
        product=product,
        environment=environment,
        scope=scope,
        state=state,
        priority=priority,
        tier=tier,
        rule_id=rule_id,
        owner=owner,
        needs_review=review == "needs_review",
    )
    repo = IncidentRepository(session)
    fold = group == "storm"
    rows = await repo.list_incidents(filters, limit=limit, offset=offset, fold_storms=fold)
    series = await repo.occurrence_series([row[0].id for row in rows])
    members = await repo.storm_members(
        [row[0].id for row in rows if fold and row[0].rule_id == STORM]
    )
    data = []
    for incident, flag, watch_status, watch_until in rows:
        folded = members.get(incident.id, [])
        data.append(
            IncidentListItem.model_validate(incident).model_copy(
                update={
                    "needs_review": flag,
                    "watch_status": watch_status,
                    "watch_until": watch_until,
                    "occurrences": incident.detection_count,
                    "occurrence_series": series[incident.id],
                    "members": [StormMemberRead.model_validate(m) for m in folded],
                    "affected_components": sorted({m.entity for m in folded}),
                }
            )
        )
    return APIResponse(success=True, data=data)


@router.get("/{incident_id}", response_model=APIResponse[IncidentRead])
async def get_incident_detail(
    incident_id: uuid.UUID, session: Session
) -> APIResponse[IncidentRead]:
    """One incident, with its diagnostic pack."""
    incident = await _incident_or_404(session, incident_id)
    data = IncidentRead.model_validate(incident).model_copy(
        update={"logged_only_reason": await logged_only_reason(session, incident)}
    )
    return APIResponse(success=True, data=data)


@router.get("/{incident_id}/usage", response_model=APIResponse[IncidentUsageRead])
async def get_incident_usage(
    incident_id: uuid.UUID, session: Session
) -> APIResponse[IncidentUsageRead]:
    """The model calls made for the incident, per agent (the Aegis agents and the SDLC ones):
    calls, input and output tokens, total time and the models used. Tokens only: the model
    registry holds no prices, so there is no cost estimate."""
    await _incident_or_404(session, incident_id)
    return APIResponse(success=True, data=await incident_usage(session, incident_id))


@router.get("/{incident_id}/timeline", response_model=APIResponse[list[IncidentEventRead]])
async def get_incident_timeline(
    incident_id: uuid.UUID, session: Session
) -> APIResponse[list[IncidentEventRead]]:
    """Everything that happened to the incident, in order (BR-INC-03)."""
    await _incident_or_404(session, incident_id)
    events = await IncidentTimeline(session).list_for(incident_id)
    return APIResponse(success=True, data=[IncidentEventRead.model_validate(e) for e in events])


@router.get("/{incident_id}/decisions", response_model=APIResponse[list[DecisionRead]])
async def get_incident_decisions(
    incident_id: uuid.UUID, session: Session
) -> APIResponse[list[DecisionRead]]:
    """What the decision gate said each time, with the input it saw."""
    await _incident_or_404(session, incident_id)
    decisions = await IncidentRepository(session).list_decisions(incident_id)
    return APIResponse(success=True, data=[DecisionRead.from_row(d) for d in decisions])


@router.get("/{incident_id}/plans", response_model=APIResponse[list[PlanRoundRead]])
async def get_incident_plans(
    incident_id: uuid.UUID, session: Session
) -> APIResponse[list[PlanRoundRead]]:
    """Every plan Planning proposed for the incident, all rounds, oldest first: an action plan,
    a code change needed, or no plan, with its fit score, tier and the instruction a person
    gave when they rejected the plan before (Aegis v2 B4)."""
    await _incident_or_404(session, incident_id)
    plans = await IncidentRepository(session).list_plans(incident_id)
    return APIResponse(success=True, data=[PlanRoundRead.from_row(p) for p in plans])


@router.get("/{incident_id}/verification", response_model=APIResponse[VerificationRead])
async def get_incident_verification(
    incident_id: uuid.UUID, session: Session
) -> APIResponse[VerificationRead]:
    """Verify's latest re-check of the incident after the product reported its action worked:
    the quiet window, each check and what happens next (Aegis v2 B6). 404 when Verify never
    ran for it."""
    await _incident_or_404(session, incident_id)
    row = await latest_verification(session, incident_id)
    if row is None:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="VERIFICATION_NOT_FOUND",
            message=f"Verify has not run for incident {incident_id}",
        )
    return APIResponse(success=True, data=verification_read(row))


@router.get("/{incident_id}/audit", response_model=APIResponse[list[AuditBlockRead]])
async def get_incident_audit(
    incident_id: uuid.UUID, session: Session
) -> APIResponse[list[AuditBlockRead]]:
    """The incident's audit trail: every ledger block about it (BR-INC-03)."""
    await _incident_or_404(session, incident_id)
    blocks = await AuditRepository(session).list_for_target("incident", str(incident_id))
    return APIResponse(success=True, data=[AuditBlockRead.model_validate(b) for b in blocks])


@router.get("/{incident_id}/approvals", response_model=APIResponse[list[ApprovalRead]])
async def get_incident_approvals(
    incident_id: uuid.UUID, session: Session
) -> APIResponse[list[ApprovalRead]]:
    """Every approval requested for the incident, oldest first."""
    await _incident_or_404(session, incident_id)
    approvals = await ApprovalService(session).list_for_incident(incident_id)
    return APIResponse(success=True, data=approvals)


@router.get("/{incident_id}/actions", response_model=APIResponse[list[ActionRunRead]])
async def get_incident_actions(
    incident_id: uuid.UUID, session: Session
) -> APIResponse[list[ActionRunRead]]:
    """Every attempt to run the incident's action, with what the product reported."""
    await _incident_or_404(session, incident_id)
    runs = await IncidentRepository(session).list_actions(incident_id)
    return APIResponse(success=True, data=[ActionRunRead.model_validate(r) for r in runs])


@router.get("/{incident_id}/solution", response_model=APIResponse[SolutionRead])
async def get_incident_solution(
    incident_id: uuid.UUID, session: Session
) -> APIResponse[SolutionRead]:
    """The suggested solution shown: the latest draft that passed validation, or the catalog's
    workaround when the AI explanation is unavailable (story 22, G24 and G27)."""
    await _incident_or_404(session, incident_id)
    shown = (
        await session.execute(
            select(IncidentSolution)
            .where(
                IncidentSolution.incident_id == incident_id, IncidentSolution.rejected.is_(False)
            )
            .order_by(IncidentSolution.version.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if shown is None:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="SOLUTION_NOT_READY",
            message="No solution yet: it is drafted when the incident opens or is confirmed",
        )
    return APIResponse(success=True, data=SolutionRead.model_validate(shown))


@router.get("/{incident_id}/solutions", response_model=APIResponse[list[SolutionRead]])
async def get_incident_solutions(
    incident_id: uuid.UUID, session: Session
) -> APIResponse[list[SolutionRead]]:
    """Every draft, oldest first, the rejected ones too, for the audit (G24, AC8)."""
    await _incident_or_404(session, incident_id)
    rows = await session.execute(
        select(IncidentSolution)
        .where(IncidentSolution.incident_id == incident_id)
        .order_by(IncidentSolution.version)
    )
    return APIResponse(success=True, data=[SolutionRead.model_validate(r) for r in rows.scalars()])


@router.get("/{incident_id}/similar", response_model=APIResponse[SimilarIncidentsRead])
async def get_similar_incidents(
    incident_id: uuid.UUID,
    session: Session,
    limit: int = Query(default=3, ge=1, le=10),
) -> APIResponse[SimilarIncidentsRead]:
    """Earlier incidents like this one, from the product's incident history, most alike first,
    each with why it matched and a link (story 24): the same rule or the same table. The
    knowledge base's past fixes and seeded examples aren't incidents, so they aren't listed
    here; the Diagnose agent still reads them when it drafts a fix."""
    incident = await _incident_or_404(session, incident_id)
    known = incident.rule_id not in (UNCLASSIFIED, STORM)
    past = await past_incidents_from_database(
        session,
        incident.product_id,
        rule_code=incident.rule_id if known else None,
        entity=incident.entity,
        exclude=incident.id,
        limit=max(limit, 5) * 2,
    )
    # Most alike first (both rule and table, then one); the newest first at equal scores.
    ranked = sorted(past, key=lambda i: -(i.score or 0))[:limit]
    return APIResponse(
        success=True,
        data=SimilarIncidentsRead(
            incidents=[SimilarIncidentRead.model_validate(i, from_attributes=True) for i in ranked],
            note=None,
        ),
    )


@router.post(
    "/{incident_id}/solution/feedback",
    response_model=APIResponse[SolutionFeedbackRead],
    status_code=status.HTTP_201_CREATED,
)
async def give_solution_feedback(
    incident_id: uuid.UUID,
    body: SolutionFeedbackIn,
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
    session: Session,
) -> APIResponse[SolutionFeedbackRead]:
    """Accept, Edit or Reject a solution version, with an optional note (G32). Any role may
    give feedback. It goes to the solution evaluation set (make export-solution-feedback)."""
    incident = await _incident_or_404(session, incident_id)
    try:
        row = await record_feedback(
            session,
            incident,
            version=body.version,
            verdict=body.verdict,
            edited_text=body.edited_text,
            note=body.note,
            expected_plan=body.expected_plan,
            actor=AuditActor.user(current_user.email),
        )
    except LookupError as exc:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND, code="SOLUTION_NOT_FOUND", message=str(exc)
        ) from exc
    except FeedbackError as exc:
        raise AppError(
            status_code=HTTP_422,
            code="INVALID_FEEDBACK",
            message=str(exc),
        ) from exc
    return APIResponse(success=True, data=SolutionFeedbackRead.model_validate(row))


@router.get(
    "/{incident_id}/solution/feedback", response_model=APIResponse[list[SolutionFeedbackRead]]
)
async def list_solution_feedback(
    incident_id: uuid.UUID, session: Session
) -> APIResponse[list[SolutionFeedbackRead]]:
    """Every piece of feedback on the incident's solutions, oldest first."""
    await _incident_or_404(session, incident_id)
    rows = await session.execute(
        select(SolutionFeedback)
        .where(SolutionFeedback.incident_id == incident_id)
        .order_by(SolutionFeedback.given_at)
    )
    return APIResponse(
        success=True, data=[SolutionFeedbackRead.model_validate(r) for r in rows.scalars()]
    )


@router.get("/{incident_id}/chat", response_model=APIResponse[list[SolutionMessageRead]])
async def get_chat(
    incident_id: uuid.UUID, session: Session
) -> APIResponse[list[SolutionMessageRead]]:
    """The conversation about the incident's solution, in order (story 27a)."""
    await _incident_or_404(session, incident_id)
    rows = await session.execute(
        select(SolutionMessage)
        .where(SolutionMessage.incident_id == incident_id)
        .order_by(SolutionMessage.seq)
    )
    return APIResponse(
        success=True, data=[SolutionMessageRead.model_validate(r) for r in rows.scalars()]
    )


@router.post(
    "/{incident_id}/chat",
    response_model=APIResponse[SolutionMessageRead],
    status_code=status.HTTP_202_ACCEPTED,
)
async def send_chat_message(
    incident_id: uuid.UUID,
    body: ChatMessageIn,
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
    session: Session,
    start_turn: Annotated[ChatStarter, Depends(get_chat_starter)],
) -> APIResponse[SolutionMessageRead]:
    """Tell the agent something about the incident, or ask it (story 27a, G36). It answers
    in a moment, and may prepare a new solution version; it never runs anything. One turn at
    a time: refused while the agent is still answering."""
    incident = await _incident_or_404(session, incident_id)
    if incident.status in ("RESOLVED", "CLOSED"):
        raise AppError(
            status_code=status.HTTP_409_CONFLICT,
            code="ALREADY_CLOSED",
            message=f"Incident {incident.incident_key} is closed",
        )
    shown = (
        await session.execute(
            select(IncidentSolution.id)
            .where(
                IncidentSolution.incident_id == incident_id, IncidentSolution.rejected.is_(False)
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if shown is None:
        raise AppError(
            status_code=status.HTTP_409_CONFLICT,
            code="SOLUTION_NOT_READY",
            message="There is no solution to talk through yet; it is drafted in a moment",
        )
    last = (
        await session.execute(
            select(SolutionMessage)
            .where(SolutionMessage.incident_id == incident_id)
            .order_by(SolutionMessage.seq.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    stale = datetime.now(UTC) - timedelta(seconds=3 * settings.chat_turn_seconds)
    if last is not None and last.role == "person" and last.created_at > stale:
        raise AppError(
            status_code=status.HTTP_409_CONFLICT,
            code="TURN_IN_PROGRESS",
            message="The agent is still answering your last message",
        )
    text = Redactor().redact_text(body.text.strip())
    seq = await next_seq(session, incident_id)
    message = SolutionMessage(
        id=uuid.uuid4(),
        incident_id=incident_id,
        seq=seq,
        role="person",
        text=text,
        tool_calls=[],
        given_by=current_user.email,
    )
    session.add(message)
    actor = AuditActor.user(current_user.email)
    await AuditRepository(session).append_block(
        "CHAT_MESSAGE",
        {"seq": seq, "role": "person", "text_digest": hashlib.sha256(text.encode()).hexdigest()},
        actor=actor,
        target_type="incident",
        target_id=str(incident_id),
    )
    await session.commit()
    await session.refresh(message)
    try:
        await start_turn(
            lifecycle.chat_workflow_id(str(incident_id), seq),
            lifecycle.solutions_task_queue(incident.product),
            ChatTurnRequest(incident_id=str(incident_id), message_id=str(message.id)),
        )
    except Exception as exc:
        # The message is saved but no turn will answer it. Say so in an agent reply: the last
        # message is then no longer the person's, so the chat is not held "in progress" for
        # minutes, and they see why.
        session.add(
            SolutionMessage(
                id=uuid.uuid4(),
                incident_id=incident_id,
                seq=await next_seq(session, incident_id),
                role="agent",
                text=(
                    "The agent could not be reached just now, so it has not seen your last "
                    "message. Send it again in a moment."
                ),
                tool_calls=[],
                given_by=DIAGNOSE_ACTOR.name,
            )
        )
        await session.commit()
        raise AppError(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            code="CORE_UNAVAILABLE",
            message="The agent could not be reached; send your message again shortly",
        ) from exc
    return APIResponse(success=True, data=SolutionMessageRead.model_validate(message))


# "Do it myself" sits beside Approve and Reject (G31): the roles that approve.
Decider = Annotated[
    CurrentUser, Depends(require_any_role(roles_from=lambda: settings.approver_roles))
]


@router.post(
    "/{incident_id}:do-it-myself",
    response_model=APIResponse[ManualAccepted],
    status_code=status.HTTP_202_ACCEPTED,
)
async def do_it_myself(
    incident_id: uuid.UUID, body: ManualIn, current_user: Decider, session: Session
) -> APIResponse[ManualAccepted]:
    """Take the incident on to do by hand (story 29, G31). A pending approval is cancelled so
    nothing runs meanwhile; the steps stay on the page until you press Done."""
    incident = await _incident_or_404(session, incident_id)
    await request_do_it_myself(incident, AuditActor.user(current_user.email), body.reason.strip())
    return APIResponse(success=True, data=ManualAccepted(incident_id=incident_id, status="taking"))


@router.post(
    "/{incident_id}:done",
    response_model=APIResponse[ManualAccepted],
    status_code=status.HTTP_202_ACCEPTED,
)
async def done_by_hand(
    incident_id: uuid.UUID, body: ManualIn, current_user: Decider, session: Session
) -> APIResponse[ManualAccepted]:
    """It's done (G31): the incident closes as fixed by hand, with your note as its record,
    which makes it fix knowledge (D5)."""
    incident = await _incident_or_404(session, incident_id)
    await request_manual_done(incident, AuditActor.user(current_user.email), body.reason.strip())
    return APIResponse(success=True, data=ManualAccepted(incident_id=incident_id, status="closing"))


@router.post(
    "/{incident_id}:repropose",
    response_model=APIResponse[ProposalAccepted],
    status_code=status.HTTP_202_ACCEPTED,
)
async def repropose_incident(
    incident_id: uuid.UUID, body: ReproposeIn, current_user: Operator, session: Session
) -> APIResponse[ProposalAccepted]:
    """Ask for another proposal, as after a rejection (G28). Whoever asks becomes its
    requester and can't approve it (G30)."""
    incident = await _incident_or_404(session, incident_id)
    await request_new_proposal(incident, AuditActor.user(current_user.email), body.reason.strip())
    return APIResponse(
        success=True, data=ProposalAccepted(incident_id=incident_id, status="proposing")
    )


@router.post(
    "/{incident_id}/solution:propose",
    response_model=APIResponse[ProposeSolutionAccepted],
    status_code=status.HTTP_202_ACCEPTED,
)
async def propose_solution_plan(
    incident_id: uuid.UUID, body: ProposeSolutionIn, current_user: Operator, session: Session
) -> APIResponse[ProposeSolutionAccepted]:
    """Ask for the shown solution's recommended plan to be proposed, as for an unknown anomaly
    whose solution suggests an action. It is decided at tier `approve` and goes through the
    gate and an approval like any plan; whoever asks can't approve it (G30)."""
    incident = await _incident_or_404(session, incident_id)
    shown = (
        await session.execute(
            select(IncidentSolution)
            .where(
                IncidentSolution.incident_id == incident_id, IncidentSolution.rejected.is_(False)
            )
            .order_by(IncidentSolution.version.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if shown is None or shown.version < body.version:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="SOLUTION_NOT_FOUND",
            message=f"Incident {incident.incident_key} has no solution version {body.version}",
        )
    if shown.version != body.version:
        raise AppError(
            status_code=status.HTTP_409_CONFLICT,
            code="SOLUTION_REPLACED",
            message=f"Version {body.version} was replaced by version {shown.version}; ask for that",
        )
    if not shown.recommended_plan:
        raise AppError(
            status_code=status.HTTP_409_CONFLICT,
            code="NO_RECOMMENDED_ACTION",
            message="This solution recommends no action, so there is nothing to propose",
        )
    await request_solution_plan(
        incident, body.version, AuditActor.user(current_user.email), body.reason.strip()
    )
    return APIResponse(
        success=True,
        data=ProposeSolutionAccepted(
            incident_id=incident_id, version=body.version, status="proposing"
        ),
    )


@router.get("/{incident_id}/resolution", response_model=APIResponse[ResolutionRead])
async def get_incident_resolution(
    incident_id: uuid.UUID, session: Session
) -> APIResponse[ResolutionRead]:
    """The resolution record, which exists once the incident has closed."""
    await _incident_or_404(session, incident_id)
    record = await IncidentRepository(session).get_resolution(incident_id)
    if record is None:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="RESOLUTION_NOT_FOUND",
            message="The incident is still open; it has no resolution record yet",
        )
    return APIResponse(success=True, data=ResolutionRead.model_validate(record))


@router.post(
    "/{incident_id}:close",
    response_model=APIResponse[CloseAccepted],
    status_code=status.HTTP_202_ACCEPTED,
)
async def close_incident(
    incident_id: uuid.UUID, body: CloseIncidentIn, current_user: Operator, session: Session
) -> APIResponse[CloseAccepted]:
    """Ask for the incident to be closed, with a reason (decision D4). The incident workflow
    records the close and the resolution record moments later."""
    incident = await _incident_or_404(session, incident_id)
    await request_close(incident, AuditActor.user(current_user.email), body.reason)
    return APIResponse(success=True, data=CloseAccepted(incident_id=incident_id))


@router.post(
    "/{incident_id}:confirm",
    response_model=APIResponse[SuspectedAccepted],
    status_code=status.HTTP_202_ACCEPTED,
)
async def confirm_incident(
    incident_id: uuid.UUID, body: ConfirmIncidentIn, current_user: Operator, session: Session
) -> APIResponse[SuspectedAccepted]:
    """Confirm a Suspected incident (story 11, G10): it becomes Open, and the planning agent
    is asked for a proposal as for any incident. 409 when it isn't Suspected."""
    incident = await _incident_or_404(session, incident_id)
    reason = (body.reason or "").strip() or "Confirmed as a real fault"
    await request_confirm(incident, AuditActor.user(current_user.email), reason)
    return APIResponse(
        success=True, data=SuspectedAccepted(incident_id=incident_id, status="confirming")
    )


@router.post(
    "/{incident_id}:dismiss",
    response_model=APIResponse[SuspectedAccepted],
    status_code=status.HTTP_202_ACCEPTED,
)
async def dismiss_incident(
    incident_id: uuid.UUID, body: DismissIncidentIn, current_user: Operator, session: Session
) -> APIResponse[SuspectedAccepted]:
    """Dismiss a Suspected incident (story 11, G10): it closes as `dismissed`, and its
    resolution record says false positive, with the reason as its note."""
    incident = await _incident_or_404(session, incident_id)
    await request_dismiss(incident, AuditActor.user(current_user.email), body.reason)
    return APIResponse(
        success=True, data=SuspectedAccepted(incident_id=incident_id, status="dismissing")
    )


@router.post("/{incident_id}:mute-errors", response_model=APIResponse[MutedErrorsRead])
async def mute_incident_errors(
    incident_id: uuid.UUID, body: MuteErrorsIn, current_user: Operator, session: Session
) -> APIResponse[MutedErrorsRead]:
    """Mute the error patterns a new-error incident was raised from, because they are noise:
    they are still counted in Log Patterns but never open an incident again until unmuted
    (audited as ERROR_PATTERN_MUTED). A Suspected incident is also dismissed, with the same
    reason. 409 when the incident wasn't raised by a new error pattern."""
    incident = await _incident_or_404(session, incident_id)
    now = datetime.now(UTC)
    muted: list[MutedPatternRead] = []
    for key in await incident_patterns(session, incident):
        try:
            row = await set_muted(
                session,
                key,
                True,
                actor=current_user.email,
                reason=body.reason,
                now=now,
                incident_id=incident.id,
            )
        except PatternNotFoundError:
            continue  # not saved yet by the signals service: nothing to mute
        muted.append(
            MutedPatternRead(
                component=row.component, template_id=row.template_id, template=row.template
            )
        )
    if not muted:
        raise AppError(
            status_code=status.HTTP_409_CONFLICT,
            code="NO_ERROR_PATTERN",
            message="This incident wasn't raised by a new error pattern: there is nothing to mute",
        )
    await session.commit()
    dismissed = incident.status == "SUSPECTED"
    if dismissed:
        await request_dismiss(incident, AuditActor.user(current_user.email), body.reason)
    return APIResponse(
        success=True,
        data=MutedErrorsRead(incident_id=incident.id, patterns=muted, dismissed=dismissed),
    )


@router.post("/{incident_id}/resolution:categorise", response_model=APIResponse[ResolutionRead])
async def categorise_resolution(
    incident_id: uuid.UUID, body: CategoriseIn, current_user: Operator, session: Session
) -> APIResponse[ResolutionRead]:
    """Categorise a closed incident's resolution record (decision D5)."""
    record = await ResolutionService(session).categorise(
        incident_id, body, AuditActor.user(current_user.email)
    )
    return APIResponse(success=True, data=ResolutionRead.model_validate(record))


@router.post(
    "/events",
    response_model=APIResponse[DetectionAccepted],
    status_code=status.HTTP_202_ACCEPTED,
)
async def ingest_detection_event(
    event: DetectionEventIn, current_user: Operator, session: Session
) -> APIResponse[DetectionAccepted]:
    """Hand a detection event to its incident workflow, which raises a new incident or adds
    the event to the open one. Answers 503 when Core can't be reached."""
    accepted = await IncidentService(session).accept_detection(
        event, AuditActor.user(current_user.email)
    )
    return APIResponse(success=True, data=accepted)
