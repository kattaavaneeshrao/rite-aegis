"""Oversight's reviews (Aegis v2 B7): every decision a model reviewed, and what people think of the
reviews. Reading is for anyone signed in; marking a review agreed or disagreed is for the people
who may approve (APPROVAL_ROLES) and Admins."""

import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_db, require_any_role
from app.core.config import settings
from app.core.errors import AppError
from app.models.oversight import OversightReview
from app.oversight.service import mark_review, summarise
from app.schemas.auth import CurrentUser
from app.schemas.common import APIResponse, OptionalReason, Reason

router = APIRouter(
    prefix="/oversight", tags=["oversight"], dependencies=[Depends(get_current_user)]
)

Session = Annotated[AsyncSession, Depends(get_db)]
KEY = r"^[A-Z][A-Z0-9_]{0,31}$"


def _markers() -> tuple[str, ...]:
    """Who may mark a review: the roles that may approve, and Admins."""
    return tuple(dict.fromkeys(("Admin", *settings.approver_roles)))


Marker = Annotated[CurrentUser, Depends(require_any_role(roles_from=_markers))]


class ReviewRead(BaseModel):
    id: uuid.UUID
    reviewed_at: datetime
    product: str
    environment: str
    incident_id: uuid.UUID | None
    incident_ref: str | None
    agent: str  # detect, diagnose, planning, verify, gate or person
    # detection, diagnosis, plan, gate, approval, rejection, verify or other
    decision_kind: str
    decision_summary: str
    audit_block_id: uuid.UUID | None
    verdict: str  # ok, concern or serious
    reason: str
    model: str | None
    human_verdict: str | None  # agreed or disagreed
    human_by: str | None
    human_at: datetime | None
    human_note: str | None
    # What the model compared, one statement each (not in the first console contract: additive).
    checks: list[str]


class SummaryRead(BaseModel):
    backlog: int
    reviewed_24h: int
    ok_24h: int
    concern_24h: int
    serious_24h: int
    unreviewed_serious: int
    cap_per_hour: int
    paused: bool
    has_model: bool


class AgreeIn(BaseModel):
    note: OptionalReason = None


class DisagreeIn(BaseModel):
    note: Reason


@router.get("/reviews", response_model=APIResponse[list[ReviewRead]])
async def list_reviews(
    session: Session,
    product: Annotated[str | None, Query(pattern=KEY)] = None,
    verdict: Literal["ok", "concern", "serious"] | None = None,
    agent: Literal["detect", "diagnose", "planning", "verify", "gate", "person"] | None = None,
    incident_id: uuid.UUID | None = None,
    human: Literal["agreed", "disagreed", "none"] | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> APIResponse[list[ReviewRead]]:
    """The newest reviews first."""
    stmt = select(OversightReview)
    if product:
        stmt = stmt.where(OversightReview.product == product)
    if verdict:
        stmt = stmt.where(OversightReview.verdict == verdict)
    if agent:
        stmt = stmt.where(OversightReview.agent == agent)
    if incident_id:
        stmt = stmt.where(OversightReview.incident_id == incident_id)
    if human == "none":
        stmt = stmt.where(OversightReview.human_verdict.is_(None))
    elif human:
        stmt = stmt.where(OversightReview.human_verdict == human)
    rows = await session.execute(
        stmt.order_by(OversightReview.reviewed_at.desc(), OversightReview.id)
        .limit(limit)
        .offset(offset)
    )
    return APIResponse(
        success=True,
        data=[ReviewRead.model_validate(r, from_attributes=True) for r in rows.scalars()],
    )


@router.get("/summary", response_model=APIResponse[SummaryRead])
async def get_summary(
    session: Session, product: Annotated[str | None, Query(pattern=KEY)] = None
) -> APIResponse[SummaryRead]:
    """What waits, what was reviewed in the last 24 hours, and whether Oversight is able to."""
    return APIResponse(success=True, data=SummaryRead(**await summarise(session, product)))


@router.get("/reviews/{review_id}", response_model=APIResponse[ReviewRead])
async def get_review(review_id: uuid.UUID, session: Session) -> APIResponse[ReviewRead]:
    review = await session.get(OversightReview, review_id)
    if review is None:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="REVIEW_NOT_FOUND",
            message="There is no such Oversight review",
        )
    return APIResponse(success=True, data=ReviewRead.model_validate(review, from_attributes=True))


@router.post("/reviews/{review_id}:agree", response_model=APIResponse[ReviewRead])
async def agree(
    review_id: uuid.UUID, body: AgreeIn, session: Session, user: Marker
) -> APIResponse[ReviewRead]:
    """The person agrees with the review (the verdict was right)."""
    review = await mark_review(session, review_id, "agreed", body.note, user)
    return APIResponse(success=True, data=ReviewRead.model_validate(review, from_attributes=True))


@router.post("/reviews/{review_id}:disagree", response_model=APIResponse[ReviewRead])
async def disagree(
    review_id: uuid.UUID, body: DisagreeIn, session: Session, user: Marker
) -> APIResponse[ReviewRead]:
    """The person disagrees with the review, and says why (3 to 500 characters)."""
    review = await mark_review(session, review_id, "disagreed", body.note, user)
    return APIResponse(success=True, data=ReviewRead.model_validate(review, from_attributes=True))
