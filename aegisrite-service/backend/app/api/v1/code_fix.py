"""An incident's code fix: approve or reject it, and the Code tab (Aegis v2 Phase 6).

Approving hands the change to the SDLC Service (app.sdlc); the console then follows it here. The
console never holds SDLC credentials: every read and every action goes through these routes, which
call the service with Aegis's signed token (app.sdlc.client) and pass its payloads through inside
Aegis's envelope. Shapes are in docs/aegis-v2/API-v2.md, "SDLC integration".
"""

import logging
import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Auditor, get_current_user, get_db, require_any_role
from app.api.v1.knowledge_docs import get_knowledge_admin
from app.core.config import settings
from app.core.database import async_session_factory
from app.knowledge.admin import KnowledgeAdmin
from app.schemas.auth import CurrentUser
from app.schemas.common import APIResponse
from app.sdlc.approvals import CodeFixApprovalService
from app.sdlc.client import SdlcClient
from app.sdlc.environment_kb import write_environment_entry
from app.sdlc.proxy import CodeFixProxy, summarise
from app.sdlc.repository import SdlcRepository
from app.sdlc.schemas import (
    CodeFixAnswerIn,
    CodeFixApproveIn,
    CodeFixAsked,
    CodeFixCancelIn,
    CodeFixChangesIn,
    CodeFixRejected,
    CodeFixRejectIn,
    CodeFixRequestIn,
    CodeFixRevertIn,
    CodeFixSummary,
    EnvironmentResolvedIn,
)
from app.sdlc.submit import Submitter
from app.services.logged_only import request_code_fix

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/incidents", tags=["code-fix"], dependencies=[Depends(get_current_user)])

Session = Annotated[AsyncSession, Depends(get_db)]
# Approving or rejecting a code change needs an approver's role and a recent sign-in, like an
# action plan (BR-APR-02, BR-AUTH-06); what follows (an answer, a cancel, a request for changes)
# needs the role only. Story S8 asks for a recent sign-in on an answer and on a request for
# changes as well (they are the approver's own words to the coding agent), so those two take
# `Approver`; only a cancel, which needs just a reason, stays with `Decider`.
Approver = Annotated[
    CurrentUser,
    Depends(require_any_role(fresh=True, roles_from=lambda: settings.approver_roles)),
]
Decider = Annotated[
    CurrentUser, Depends(require_any_role(roles_from=lambda: settings.approver_roles))
]


def get_sdlc_client() -> SdlcClient:
    """The SDLC Service client; tests replace it."""
    return SdlcClient.from_settings()


Client = Annotated[SdlcClient, Depends(get_sdlc_client)]
Knowledge = Annotated[KnowledgeAdmin, Depends(get_knowledge_admin)]


@router.post(
    "/{incident_id}/code-fix:approve",
    response_model=APIResponse[CodeFixSummary],
    status_code=status.HTTP_202_ACCEPTED,
)
async def approve_code_fix(
    incident_id: uuid.UUID,
    body: CodeFixApproveIn,
    user: Approver,
    session: Session,
    auditor: Auditor,
    client: Client,
    request: Request,
) -> APIResponse[CodeFixSummary]:
    """Approve the code change Planning said the incident needs, with a reason. Not whoever caused
    the proposal or raised the incident (403 `SELF_APPROVAL`); the incident must be waiting for a
    code fix (409 `NOT_AWAITING_CODE_FIX`) with none already in progress (409
    `CODE_FIX_IN_PROGRESS`). It is recorded in the audit ledger and on the timeline, then sent to
    the SDLC Service at once; if the service cannot be reached it is retried (the answer shows
    status `SUBMITTING` with `last_error`)."""
    item = await CodeFixApprovalService(session, auditor=auditor).approve(
        incident_id, user=user, reason=body.reason, path=request.url.path
    )
    try:
        await Submitter(async_session_factory, client).attempt(item.id)
    except Exception:  # the approval stands; the retry task sends it
        logger.exception("The code fix of incident %s was not sent at once", incident_id)
    await session.refresh(item)
    count = await SdlcRepository(session).count_for_incident(incident_id)
    return APIResponse(success=True, data=summarise(item, count))


@router.post("/{incident_id}/code-fix:request", response_model=APIResponse[CodeFixAsked])
async def request_code_fix_anyway(
    incident_id: uuid.UUID, body: CodeFixRequestIn, user: Approver, session: Session
) -> APIResponse[CodeFixAsked]:
    """Ask for a code fix on an incident that was logged only (Planning gave no plan). It moves
    onto the code-fix approval path as if Planning had said a code change is needed, recorded on
    the timeline and in the audit ledger; someone else then approves or rejects it (the person
    asking cannot). 409 `NOT_LOGGED_ONLY` or `CODE_FIX_IN_PROGRESS`."""
    incident = await request_code_fix(session, incident_id, user=user, reason=body.reason)
    return APIResponse(
        success=True, data=CodeFixAsked(incident_id=incident_id, status=incident.status)
    )


@router.post("/{incident_id}/code-fix:reject", response_model=APIResponse[CodeFixRejected])
async def reject_code_fix(
    incident_id: uuid.UUID,
    body: CodeFixRejectIn,
    user: Approver,
    session: Session,
    auditor: Auditor,
    request: Request,
) -> APIResponse[CodeFixRejected]:
    """Turn the code change down, with a reason. The incident stays open for people, as after
    rejecting an action plan: ask for another proposal, do it by hand, or close it."""
    await CodeFixApprovalService(session, auditor=auditor).reject(
        incident_id, user=user, reason=body.reason, path=request.url.path
    )
    return APIResponse(success=True, data=CodeFixRejected(incident_id=incident_id))


# --- the Code tab ---


@router.get("/{incident_id}/code", response_model=APIResponse[CodeFixSummary])
async def get_code_fix(
    incident_id: uuid.UUID, session: Session, client: Client
) -> APIResponse[CodeFixSummary]:
    """The incident's latest code fix: its status, round, "not reproduced", pull request link and
    approval. 404 `CODE_FIX_NOT_FOUND` when none was approved."""
    return APIResponse(success=True, data=await CodeFixProxy(session, client).summary(incident_id))


@router.get("/{incident_id}/code/steps")
async def get_code_fix_steps(
    incident_id: uuid.UUID,
    session: Session,
    client: Client,
    after: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    source: Annotated[Literal["events", "service"] | None, Query()] = None,
) -> APIResponse[object]:
    """The work item's steps (what was decided and why), oldest first, after a step id. By default
    the progress lines the SDLC Service pushed as `step` events and Aegis stored (`id` is their
    position), or, when there are none, the service's own step log. `source=service` asks for that
    log always (it is the full, hash-chained one); `source=events` only for the stored lines.
    `[]` until the service has the work item."""
    steps = await CodeFixProxy(session, client).steps(
        incident_id, after=after, limit=limit, source=source
    )
    return APIResponse(success=True, data=steps)


@router.get("/{incident_id}/code/questions")
async def get_code_fix_questions(
    incident_id: uuid.UUID, session: Session, client: Client
) -> APIResponse[object]:
    """Every question the coding agent asked, oldest first, with its answer once given."""
    return APIResponse(
        success=True, data=await CodeFixProxy(session, client).questions(incident_id)
    )


@router.get("/{incident_id}/code/diff")
async def get_code_fix_diff(
    incident_id: uuid.UUID, session: Session, client: Client
) -> APIResponse[object]:
    """The change, as the SDLC Service holds it. 409 `CODE_FIX_NOT_SENT` until the service has
    the work item."""
    return APIResponse(success=True, data=await CodeFixProxy(session, client).diff(incident_id))


@router.get("/{incident_id}/code/findings")
async def get_code_fix_findings(
    incident_id: uuid.UUID, session: Session, client: Client
) -> APIResponse[object]:
    """The scanners' and the reviewer's findings (the work item's `findings`; `[]` if none)."""
    return APIResponse(success=True, data=await CodeFixProxy(session, client).findings(incident_id))


# --- what a person does ---


@router.post("/{incident_id}/code/answers", response_model=APIResponse[CodeFixSummary])
async def answer_code_fix_question(
    incident_id: uuid.UUID,
    body: CodeFixAnswerIn,
    user: Approver,
    session: Session,
    client: Client,
) -> APIResponse[CodeFixSummary]:
    """Answer the coding agent's open question. 409 `NO_OPEN_QUESTION` or `QUESTION_MISMATCH`
    when the service has no such open question."""
    data = await CodeFixProxy(session, client).answer(
        incident_id, user=user, question_id=body.question_id, text=body.text
    )
    return APIResponse(success=True, data=data)


@router.post("/{incident_id}/code:cancel", response_model=APIResponse[CodeFixSummary])
async def cancel_code_fix(
    incident_id: uuid.UUID,
    body: CodeFixCancelIn,
    user: Decider,
    session: Session,
    client: Client,
) -> APIResponse[CodeFixSummary]:
    """Stop the work for good. The service ends it as cancelled (its `failed` event follows, and
    the incident stays open for people). 409 `ALREADY_FINISHED` when it ended another way."""
    data = await CodeFixProxy(session, client).cancel(incident_id, user=user, reason=body.reason)
    return APIResponse(success=True, data=data)


@router.post("/{incident_id}/code:request-changes", response_model=APIResponse[CodeFixSummary])
async def request_code_fix_changes(
    incident_id: uuid.UUID,
    body: CodeFixChangesIn,
    user: Approver,
    session: Session,
    client: Client,
) -> APIResponse[CodeFixSummary]:
    """Send the pull request back to the coding agent with the reviewer's comments (the next
    round, within the budget of three). 409 `NOT_DONE` unless the status is `DONE`."""
    data = await CodeFixProxy(session, client).request_changes(
        incident_id, user=user, text=body.text
    )
    return APIResponse(success=True, data=data)


@router.post("/{incident_id}/sdlc/environment-resolved", response_model=APIResponse[CodeFixSummary])
async def confirm_environment_resolved(
    incident_id: uuid.UUID,
    body: EnvironmentResolvedIn,
    user: Decider,
    session: Session,
    client: Client,
    knowledge: Knowledge,
) -> APIResponse[CodeFixSummary]:
    """Confirm the environment problem Pre QA found is fixed, with an optional note. The SDLC
    Service closes the work item; the step is on the timeline and in the audit ledger, and the
    problem, cause, suggested fix and the note go to the knowledge base (a failure there is
    logged, the confirmation stands). 409 `NOT_ENVIRONMENT_ISSUE` unless the work item is waiting
    on its environment."""
    item = await CodeFixProxy(session, client).environment_resolved(
        incident_id, user=user, note=body.note
    )
    await write_environment_entry(session, knowledge, incident_id, note=body.note)
    count = await SdlcRepository(session).count_for_incident(incident_id)
    return APIResponse(success=True, data=summarise(item, count))


@router.post("/{incident_id}/sdlc/revert", response_model=APIResponse[CodeFixSummary])
async def revert_code_fix(
    incident_id: uuid.UUID,
    body: CodeFixRevertIn,
    user: Approver,
    session: Session,
    client: Client,
) -> APIResponse[CodeFixSummary]:
    """Revert the merged fix, with a reason (Post QA failed, or the fix misbehaves). The SDLC
    Service opens a pull request that undoes the merge on the code host; it is never merged here,
    a person reviews and merges it there. The step is on the timeline (`CODE_FIX_REVERT_REQUESTED`,
    then `CODE_FIX_REVERT_OPENED` from the service's `revert_opened` event) and in the audit
    ledger, and the answer carries `revert_pr_url` and `revert_pr_number`. 409 `NOT_MERGED` unless
    the pull request was merged, 409 `REVERT_ALREADY_OPENED`, 422 `REVERT_NOT_SUPPORTED` when the
    code host cannot revert it."""
    data = await CodeFixProxy(session, client).revert(incident_id, user=user, reason=body.reason)
    return APIResponse(success=True, data=data)
