"""Acting from a Teams card or an email: the page a signed action link opens (app.notifications.
actlinks).

Two calls, both for a signed-in person and both with the token in the body (not the address, so it
isn't logged):

- `POST /act-links:resolve` checks the token and says what confirming would do. It never acts.
- `POST /act-links:confirm` runs the action, as the signed-in person: the same endpoint function
  the console's own button calls, so the role, the recent sign-in and the second-person rule are
  the ones the console applies. The link's single use is taken just before, and given back if the
  action is refused. The step is written to the audit ledger as acted on from Teams or email.
"""

import logging
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, Response, status
from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Auditor, get_current_user, get_db, require_any_role
from app.api.v1 import approvals as approvals_api
from app.api.v1 import code_fix as code_fix_api
from app.api.v1.knowledge_docs import get_knowledge_admin
from app.core.config import settings
from app.core.database import async_session_factory
from app.core.errors import HTTP_422, AppError
from app.executor.signing import Signer, SigningUnavailableError, load_signer
from app.knowledge.admin import KnowledgeAdmin
from app.models.approval import Approval
from app.models.incident import Incident
from app.models.incident_event import IncidentEvent
from app.models.sdlc import ENVIRONMENT_ISSUE
from app.notifications import actlinks
from app.notifications.actlinks import ActClaims, ActLinkError
from app.notifications.poller import _step_lines
from app.repositories.audit_repo import AuditRepository
from app.schemas.approval import ApprovalDecisionIn, ApprovalRejectIn
from app.schemas.audit import AuditActor
from app.schemas.auth import CurrentUser
from app.schemas.common import APIResponse
from app.sdlc.repository import SdlcRepository
from app.sdlc.schemas import (
    CodeFixAnswerIn,
    CodeFixApproveIn,
    CodeFixRejectIn,
    EnvironmentResolvedIn,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["act-links"], dependencies=[Depends(get_current_user)])

Session = Annotated[AsyncSession, Depends(get_db)]
Token = Annotated[str, StringConstraints(min_length=1, max_length=2048)]
Me = Annotated[CurrentUser, Depends(get_current_user)]

_CHANNEL_NAME = {"teams": "Teams", "email": "email"}
# What each action is called on the page, whether it asks for a recent sign-in (as the console's
# own button does), and what the person types.
_VERB = {
    actlinks.APPROVAL_APPROVE: "Approve the action",
    actlinks.APPROVAL_REJECT: "Reject the action",
    actlinks.CODE_FIX_APPROVE: "Approve the code fix",
    actlinks.CODE_FIX_REJECT: "Reject the code fix",
    actlinks.ENVIRONMENT_RESOLVED: "Confirm the environment is fixed",
    actlinks.QUESTION_ANSWER: "Answer the coding agent",
}
_FRESH = {
    actlinks.APPROVAL_APPROVE: True,
    actlinks.APPROVAL_REJECT: True,
    actlinks.CODE_FIX_APPROVE: True,
    actlinks.CODE_FIX_REJECT: True,
    actlinks.ENVIRONMENT_RESOLVED: False,
    actlinks.QUESTION_ANSWER: True,
}
_INPUT = {
    "reason": ("Reason", True),
    "text": ("Your answer", True),
    "note": ("Note (optional)", False),
}
_INPUT_OF = {
    actlinks.APPROVAL_APPROVE: "reason",
    actlinks.APPROVAL_REJECT: "reason",
    actlinks.CODE_FIX_APPROVE: "reason",
    actlinks.CODE_FIX_REJECT: "reason",
    actlinks.ENVIRONMENT_RESOLVED: "note",
    actlinks.QUESTION_ANSWER: "text",
}


def _unavailable() -> AppError:
    return AppError(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        code="ACT_LINK_UNAVAILABLE",
        message="Aegis can't check action links right now. Open the incident instead.",
    )


def get_act_signer() -> Signer:
    """The key action links are signed and checked with; tests replace it."""
    try:
        return load_signer()
    except SigningUnavailableError as exc:
        raise _unavailable() from exc


SignerDep = Annotated[Signer, Depends(get_act_signer)]


class ActTokenIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: Token


class ActConfirmIn(ActTokenIn):
    reason: str = ""
    text: str = ""
    note: str = ""
    # The question the page showed: the answer goes to that one, not to a newer one.
    question_id: str | None = None


class ActIncident(BaseModel):
    id: uuid.UUID
    key: str
    title: str
    product: str
    environment: str
    priority: str


class ActInput(BaseModel):
    name: str
    label: str
    required: bool


class ActLinkRead(BaseModel):
    """What confirming the link would do."""

    action: str
    verb: str
    tone: str  # primary or danger
    channel: str
    incident: ActIncident
    lines: list[str]
    input: ActInput
    question_id: str | None = None
    expires_at: str


class ActDone(BaseModel):
    action: str
    incident_id: uuid.UUID
    message: str
    # False when the decision is still being recorded (the console's 202).
    settled: bool = True


def _problem(error: ActLinkError) -> AppError:
    code = {
        "ACT_LINK_EXPIRED": status.HTTP_410_GONE,
        "ACT_LINK_USED": status.HTTP_409_CONFLICT,
    }.get(error.code, status.HTTP_400_BAD_REQUEST)
    return AppError(status_code=code, code=error.code, message=error.message)


def _checked(token: str, signer: Signer) -> ActClaims:
    try:
        return actlinks.read(token, signer)
    except ActLinkError as error:
        raise _problem(error) from error


async def _role(request: Request, user: CurrentUser, auditor: Auditor, *, fresh: bool) -> None:
    """The console's own role (and, for `fresh`, recent sign-in) check for the action."""
    checker = require_any_role(fresh=fresh, roles_from=lambda: settings.approver_roles)
    await checker(request, user, auditor)


async def _incident(session: AsyncSession, claims: ActClaims) -> Incident:
    incident = await session.get(Incident, uuid.UUID(claims.incident_id))
    if incident is None:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="INCIDENT_NOT_FOUND",
            message="This incident no longer exists.",
        )
    return incident


def _not_waiting(message: str) -> AppError:
    return AppError(status_code=status.HTTP_409_CONFLICT, code="ACT_NOT_WAITING", message=message)


def _one_line(text: str, limit: int) -> str:
    return " ".join(text.split())[:limit]


async def _lines_and_question(
    session: AsyncSession, claims: ActClaims, user: CurrentUser
) -> tuple[list[str], str | None]:
    """What the person is asked about, and (for an answer) the open question's id. Raises 409
    `ACT_NOT_WAITING` when there is nothing left to act on."""
    incident_id = uuid.UUID(claims.incident_id)
    if claims.action in actlinks.APPROVAL_ACTIONS:
        approval = await session.get(Approval, uuid.UUID(claims.subject))
        if approval is None or approval.incident_id != incident_id:
            raise _not_waiting("This approval no longer exists.")
        if approval.state != "pending":
            raise _not_waiting(f"This approval is already {approval.state}.")
        mine = user.email.lower()
        if mine in {(approval.requested_by or "").lower(), (approval.raised_by or "").lower()}:
            raise AppError(
                status_code=status.HTTP_403_FORBIDDEN,
                code="SELF_APPROVAL",
                message="You caused this proposal or raised this incident, so someone else "
                "must decide it.",
            )
        return list(_step_lines(approval.plan) or _step_lines([approval.preview])), None
    repo = SdlcRepository(session)
    if claims.action in (actlinks.CODE_FIX_APPROVE, actlinks.CODE_FIX_REJECT):
        decision = await repo.latest_code_change(incident_id)
        change = _one_line((decision.code_change if decision else "") or "", 600)
        return ([change] if change else []), None
    item = await repo.latest_for_incident(incident_id)
    if claims.action == actlinks.ENVIRONMENT_RESOLVED:
        if item is None or item.status != ENVIRONMENT_ISSUE:
            raise _not_waiting("The code fix is no longer waiting on its environment.")
        event = await session.scalar(
            select(IncidentEvent)
            .where(
                IncidentEvent.incident_id == incident_id,
                IncidentEvent.type == "CODE_FIX_ENVIRONMENT_ISSUE",
            )
            .order_by(IncidentEvent.occurred_at.desc())
            .limit(1)
        )
        data: dict[str, Any] = (event.data if event else None) or {}
        found = [_one_line(str(data.get(k) or ""), 400) for k in ("summary", "suggested_fix")]
        return [line for line in found if line], None
    question = item.open_question if item is not None else None
    if not isinstance(question, dict) or not question.get("id"):
        raise _not_waiting("The coding agent has no open question (it may be answered already).")
    return [_one_line(str(question.get("question") or ""), 1500)], str(question["id"])


@router.post("/act-links:resolve", response_model=APIResponse[ActLinkRead])
async def resolve_act_link(
    body: ActTokenIn,
    request: Request,
    user: Me,
    session: Session,
    auditor: Auditor,
    signer: SignerDep,
) -> APIResponse[ActLinkRead]:
    """What the link would do, for a signed-in approver. Nothing is changed and the link's use is
    not taken. 400 `ACT_LINK_INVALID`, 410 `ACT_LINK_EXPIRED`, 409 `ACT_LINK_USED` or
    `ACT_NOT_WAITING`, 403 for a person who may not decide."""
    claims = _checked(body.token, signer)
    await _role(request, user, auditor, fresh=False)
    if not await actlinks.is_unused(session, claims):
        raise _problem(actlinks.used_error())
    incident = await _incident(session, claims)
    lines, question_id = await _lines_and_question(session, claims, user)
    name = _INPUT_OF[claims.action]
    label, required = _INPUT[name]
    return APIResponse(
        success=True,
        data=ActLinkRead(
            action=claims.action,
            verb=_VERB[claims.action],
            tone="danger" if claims.action.endswith(".reject") else "primary",
            channel=claims.channel,
            incident=ActIncident(
                id=incident.id,
                key=incident.incident_key,
                title=incident.title,
                product=incident.product,
                environment=incident.environment,
                priority=incident.priority,
            ),
            lines=lines,
            input=ActInput(name=name, label=label, required=required),
            question_id=question_id,
            expires_at=claims.expires_at.isoformat(),
        ),
    )


def _bad_input(error: ValidationError) -> AppError:
    found = error.errors()
    message = str(found[0].get("msg")) if found else "Check what you typed"
    return AppError(
        status_code=HTTP_422,
        code="ACT_BAD_INPUT",
        message=message.removeprefix("Value error, "),
    )


def _check_input(claims: ActClaims, body: ActConfirmIn) -> None:
    """The person's own words are checked before the link is used: a typo must not spend it."""
    try:
        match _INPUT_OF[claims.action]:
            case "reason":
                ApprovalDecisionIn(reason=body.reason)
            case "text":
                CodeFixAnswerIn(question_id=uuid.uuid4(), text=body.text)
            case _:
                EnvironmentResolvedIn(note=body.note)
    except ValidationError as error:
        raise _bad_input(error) from error


async def _decide_approval(
    claims: ActClaims,
    body: ActConfirmIn,
    user: CurrentUser,
    session: AsyncSession,
    auditor: Auditor,
    request: Request,
    signaller: approvals_api.SignallerDep,
) -> tuple[str, bool]:
    approval_id = uuid.UUID(claims.subject)
    approve = claims.action == actlinks.APPROVAL_APPROVE
    if approve:
        decided = await approvals_api.approve(
            approval_id,
            ApprovalDecisionIn(reason=body.reason),
            user,
            session,
            signaller,
            auditor,
            request,
            Response(),
        )
    else:
        decided = await approvals_api.reject(
            approval_id,
            ApprovalRejectIn(reason=body.reason),
            user,
            session,
            signaller,
            auditor,
            request,
            Response(),
        )
    settled = bool(decided.data and decided.data.settled)
    if not settled:
        return "Recorded; the decision is being applied.", False
    return f"Recorded: the action is {'approved' if approve else 'rejected'}.", True


async def _run(
    claims: ActClaims,
    body: ActConfirmIn,
    *,
    user: CurrentUser,
    session: AsyncSession,
    auditor: Auditor,
    request: Request,
    signaller: approvals_api.SignallerDep,
    client: code_fix_api.Client,
    knowledge: KnowledgeAdmin,
) -> tuple[str, bool]:
    """The console's own endpoint function for the action; returns what to tell the person, and
    whether it settled."""
    incident_id = uuid.UUID(claims.incident_id)
    action = claims.action
    if action in actlinks.APPROVAL_ACTIONS:
        return await _decide_approval(claims, body, user, session, auditor, request, signaller)
    if action == actlinks.CODE_FIX_APPROVE:
        await code_fix_api.approve_code_fix(
            incident_id,
            CodeFixApproveIn(reason=body.reason),
            user,
            session,
            auditor,
            client,
            request,
        )
        return "The code fix is approved and on its way to the coding agent.", True
    if action == actlinks.CODE_FIX_REJECT:
        await code_fix_api.reject_code_fix(
            incident_id, CodeFixRejectIn(reason=body.reason), user, session, auditor, request
        )
        return "The code fix is rejected. The incident stays open for people.", True
    if action == actlinks.ENVIRONMENT_RESOLVED:
        await code_fix_api.confirm_environment_resolved(
            incident_id, EnvironmentResolvedIn(note=body.note), user, session, client, knowledge
        )
        return "Confirmed: the code fix carries on.", True
    _, question_id = await _lines_and_question(session, claims, user)
    if not body.question_id or body.question_id != question_id:
        raise AppError(
            status_code=status.HTTP_409_CONFLICT,
            code="QUESTION_CHANGED",
            message="The coding agent's question changed. Reload this page to see the new one.",
        )
    await code_fix_api.answer_code_fix_question(
        incident_id,
        CodeFixAnswerIn(question_id=uuid.UUID(question_id), text=body.text),
        user,
        session,
        client,
    )
    return "Answered: the coding agent carries on.", True


@router.post("/act-links:confirm", response_model=APIResponse[ActDone])
async def confirm_act_link(
    body: ActConfirmIn,
    request: Request,
    user: Me,
    session: Session,
    auditor: Auditor,
    signer: SignerDep,
    signaller: approvals_api.SignallerDep,
    client: code_fix_api.Client,
    knowledge: Annotated[KnowledgeAdmin, Depends(get_knowledge_admin)],
) -> APIResponse[ActDone]:
    """Do what the link says, as the signed-in person, once. The same checks as the console's own
    button (role, recent sign-in, not the person who caused the proposal), then the same action.
    If the action is refused the link can be used again until it expires."""
    claims = _checked(body.token, signer)
    await _role(request, user, auditor, fresh=_FRESH[claims.action])
    _check_input(claims, body)
    if not await actlinks.claim(session, claims, by=user.email):
        raise _problem(actlinks.used_error())
    try:
        message, settled = await _run(
            claims,
            body,
            user=user,
            session=session,
            auditor=auditor,
            request=request,
            signaller=signaller,
            client=client,
            knowledge=knowledge,
        )
    except BaseException:
        await session.rollback()
        await actlinks.release(session, claims)
        raise
    await _audit(claims, user)
    return APIResponse(
        success=True,
        data=ActDone(
            action=claims.action,
            incident_id=uuid.UUID(claims.incident_id),
            message=message,
            settled=settled,
        ),
    )


async def _audit(claims: ActClaims, user: CurrentUser) -> None:
    """Write that the person acted from the card or email (the action's own ledger entry is
    written by the action). The action stands if this fails, so it is logged, not raised."""
    try:
        async with async_session_factory() as session:
            await AuditRepository(session).append_block(
                "ACT_LINK_USED",
                actlinks.as_claims_dict(claims) | {"nonce": claims.nonce},
                actor=AuditActor.user(user.email),
                target_type="incident",
                target_id=claims.incident_id,
                reason=f"Acted from {_CHANNEL_NAME.get(claims.channel, claims.channel)}: "
                f"{_VERB[claims.action].lower()}",
            )
            await session.commit()
    except Exception:
        logger.exception("Could not write the action link's use to the audit ledger")
