"""Fix records: what Verify drafts for a verified incident, for a person to approve into the
knowledge base or reject (Aegis v2 B6).

Reading needs a signed-in person. Deciding needs an approver's role (APPROVAL_ROLES, as for
approving an action plan) and a recent sign-in. Approving pushes the record to the knowledge base;
when that is unavailable the record stays approved with `kb_pushed` false and is pushed later.
"""

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_db, require_any_role
from app.api.v1.knowledge_docs import get_knowledge_admin
from app.core.config import settings
from app.knowledge.admin import KnowledgeAdmin
from app.schemas.auth import CurrentUser
from app.schemas.common import APIResponse
from app.schemas.verification import FixRecordDecisionIn, FixRecordRead
from app.verify.service import FixRecordService

router = APIRouter(
    prefix="/fix-records", tags=["fix-records"], dependencies=[Depends(get_current_user)]
)

Session = Annotated[AsyncSession, Depends(get_db)]
# The same people who approve an action plan, with a recent sign-in (BR-APR-02, BR-AUTH-06).
Approver = Annotated[
    CurrentUser,
    Depends(require_any_role(fresh=True, roles_from=lambda: settings.approver_roles)),
]


Knowledge = Annotated[KnowledgeAdmin, Depends(get_knowledge_admin)]


@router.get("", response_model=APIResponse[list[FixRecordRead]])
async def list_fix_records(
    session: Session,
    product: str | None = Query(default=None),
    status: Literal["pending", "approved", "rejected"] | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> APIResponse[list[FixRecordRead]]:
    """Fix records, newest first; filter by product and status."""
    records = await FixRecordService(session).list_records(
        product=product, status_filter=status, limit=limit, offset=offset
    )
    return APIResponse(success=True, data=records)


@router.get("/{record_id}", response_model=APIResponse[FixRecordRead])
async def get_fix_record(record_id: uuid.UUID, session: Session) -> APIResponse[FixRecordRead]:
    return APIResponse(success=True, data=await FixRecordService(session).get(record_id))


@router.post("/{record_id}:approve", response_model=APIResponse[FixRecordRead])
async def approve_fix_record(
    record_id: uuid.UUID,
    body: FixRecordDecisionIn,
    user: Approver,
    session: Session,
    knowledge: Knowledge,
) -> APIResponse[FixRecordRead]:
    """Approve the record with a reason: it is pushed to the knowledge base as a past fix. When
    the knowledge base cannot be reached the record is approved with `kb_pushed` false and
    pushed later. 409 ALREADY_DECIDED when it is not pending."""
    record = await FixRecordService(session, knowledge=knowledge).decide(
        record_id, approve=True, reason=body.reason, user_email=user.email
    )
    return APIResponse(success=True, data=record)


@router.post("/{record_id}:reject", response_model=APIResponse[FixRecordRead])
async def reject_fix_record(
    record_id: uuid.UUID,
    body: FixRecordDecisionIn,
    user: Approver,
    session: Session,
) -> APIResponse[FixRecordRead]:
    """Reject the record with a reason: it never reaches the knowledge base. 409
    ALREADY_DECIDED when it is not pending."""
    record = await FixRecordService(session).decide(
        record_id, approve=False, reason=body.reason, user_email=user.email
    )
    return APIResponse(success=True, data=record)
