"""Pending approvals, and approving or rejecting them (TRD 15.2, BRD 6.5)."""

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Auditor, get_current_user, get_db, require_any_role
from app.core.config import settings
from app.schemas.approval import (
    ApprovalDecided,
    ApprovalDecisionIn,
    ApprovalRead,
    ApprovalRejectIn,
)
from app.schemas.auth import CurrentUser
from app.schemas.common import APIResponse
from app.services.approval_service import ApprovalService, Signaller, signal_decision

router = APIRouter(
    prefix="/approvals", tags=["approvals"], dependencies=[Depends(get_current_user)]
)

Session = Annotated[AsyncSession, Depends(get_db)]
# Approvers hold a role APPROVAL_ROLES names (G29) and signed in recently (BR-APR-02,
# BR-AUTH-06); the requester never may (G30, checked by the approval service and workflow).
Approver = Annotated[
    CurrentUser,
    Depends(require_any_role(fresh=True, roles_from=lambda: settings.approver_roles)),
]


def get_approval_signaller() -> Signaller:
    """Sends decisions to ApprovalWorkflows; tests replace it."""
    return signal_decision


SignallerDep = Annotated[Signaller, Depends(get_approval_signaller)]


@router.get("", response_model=APIResponse[list[ApprovalRead]])
async def list_approvals(
    session: Session,
    state: Literal["pending", "approved", "rejected", "expired", "cancelled", "all"] = Query(
        default="pending"
    ),
    product: str | None = Query(default=None),
    environment: str | None = Query(default=None),
    priority: str | None = Query(default=None),
    rule: str | None = Query(default=None, description="a fault code, or unclassified"),
    limit: int = Query(default=100, ge=1, le=500),
) -> APIResponse[list[ApprovalRead]]:
    """Approval requests; by default the pending ones, oldest first, each with its fault and
    the solution shown in a line (story 28)."""
    approvals = await ApprovalService(session).list_approvals(
        state=None if state == "all" else state,
        product=product,
        environment=environment,
        priority=priority,
        rule=rule,
        limit=limit,
    )
    return APIResponse(success=True, data=approvals)


@router.get("/{approval_id}", response_model=APIResponse[ApprovalRead])
async def get_approval(approval_id: uuid.UUID, session: Session) -> APIResponse[ApprovalRead]:
    return APIResponse(success=True, data=await ApprovalService(session).get(approval_id))


async def _decide(
    approval_id: uuid.UUID,
    body: ApprovalDecisionIn | ApprovalRejectIn,
    *,
    approve: bool,
    user: CurrentUser,
    session: AsyncSession,
    signaller: Signaller,
    auditor: Auditor,
    request: Request,
    response: Response,
) -> APIResponse[ApprovalDecided]:
    decided = await ApprovalService(session, signaller=signaller, auditor=auditor).decide(
        approval_id,
        approve=approve,
        reason=body.effective_reason if isinstance(body, ApprovalRejectIn) else body.reason,
        user=user,
        path=request.url.path,
        instruction=body.instruction if isinstance(body, ApprovalRejectIn) else None,
    )
    if not decided.settled:
        response.status_code = status.HTTP_202_ACCEPTED
    return APIResponse(
        success=True, data=ApprovalDecided(approval=decided.approval, settled=decided.settled)
    )


@router.post("/{approval_id}:approve", response_model=APIResponse[ApprovalDecided])
async def approve(
    approval_id: uuid.UUID,
    body: ApprovalDecisionIn,
    user: Approver,
    session: Session,
    signaller: SignallerDep,
    auditor: Auditor,
    request: Request,
    response: Response,
) -> APIResponse[ApprovalDecided]:
    """Approve the action, with a reason. Not the person who raised the incident; the first
    decision wins (409 otherwise). 202 if it is still being recorded."""
    return await _decide(
        approval_id,
        body,
        approve=True,
        user=user,
        session=session,
        signaller=signaller,
        auditor=auditor,
        request=request,
        response=response,
    )


@router.post("/{approval_id}:reject", response_model=APIResponse[ApprovalDecided])
async def reject(
    approval_id: uuid.UUID,
    body: ApprovalRejectIn,
    user: Approver,
    session: Session,
    signaller: SignallerDep,
    auditor: Auditor,
    request: Request,
    response: Response,
) -> APIResponse[ApprovalDecided]:
    """Reject the action, with a reason and/or an instruction for Planning. The incident stays
    open for people (G28). With an `instruction` Planning plans again with it (it quotes it as
    data) and the new plan goes through the gate and a person once more; after three rounds
    Planning stops and waits for people."""
    return await _decide(
        approval_id,
        body,
        approve=False,
        user=user,
        session=session,
        signaller=signaller,
        auditor=auditor,
        request=request,
        response=response,
    )
