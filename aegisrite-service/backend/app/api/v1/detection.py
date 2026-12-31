"""The dismissal log and its weekly review (story 15, AC11, detection plan 9 and 12).

Any signed-in role may read the log and review it, in line with "everyone has access for now"
(14 Oct 2026).
"""

import uuid
from datetime import UTC, date, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_db
from app.core.errors import HTTP_422, AppError
from app.detection.reviews import (
    ReviewError,
    dismissals,
    last_full_week,
    record_verdict,
    week_of,
)
from app.models.detection import DetectionCandidate, DetectionDecision, DismissalReview
from app.schemas.audit import AuditActor
from app.schemas.auth import CurrentUser
from app.schemas.common import APIResponse
from app.schemas.detection import DismissalRead, ReviewRead, ReviewVerdictIn

router = APIRouter(prefix="/detection", tags=["detection"])

Session = Annotated[AsyncSession, Depends(get_db)]
SignedIn = Annotated[CurrentUser, Depends(get_current_user)]


def _dismissal(decision: DetectionDecision, candidate: DetectionCandidate) -> dict[str, object]:
    evidence = candidate.body.get("evidence") or [{}]
    return {
        "candidate_id": candidate.id,
        "product": candidate.product,
        "environment": candidate.environment,
        "kind": candidate.kind,
        "component": candidate.component,
        "entity": candidate.entity,
        "first_seen": candidate.first_seen,
        "decided_at": decision.decided_at,
        "decided_by": decision.decided_by,
        "confidence": decision.confidence,
        "reasoning": decision.reasoning,
        "line": str(evidence[-1].get("line", "")),
        "lines": len(evidence),
    }


@router.get("/dismissals", response_model=APIResponse[list[DismissalRead]])
async def list_dismissals(
    session: Session,
    _: SignedIn,
    week: Annotated[date | None, Query()] = None,
    product: str | None = Query(default=None),
    kind: str | None = Query(default=None),
    component: str | None = Query(default=None),
    limit: int = Query(default=200, ge=1, le=1000),
) -> APIResponse[list[DismissalRead]]:
    """Every dismissed candidate, newest first, with the reason (AC11). `week` is any day of
    the week; its Monday is used."""
    rows = await dismissals(
        session,
        week=week_of(week) if week else None,
        product=product,
        kind=kind,
        component=component,
        limit=limit,
    )
    data = [DismissalRead.model_validate(_dismissal(d, c)) for d, c in rows]
    return APIResponse(success=True, data=data)


@router.get("/reviews", response_model=APIResponse[list[ReviewRead]])
async def list_reviews(
    session: Session,
    _: SignedIn,
    week: Annotated[date | None, Query()] = None,
) -> APIResponse[list[ReviewRead]]:
    """The week's review sample: low-confidence dismissals, then the random ones. Without
    `week`, the last full week."""
    monday = week_of(week) if week else last_full_week(datetime.now(UTC).date())
    rows = await session.execute(
        select(DismissalReview, DetectionDecision, DetectionCandidate)
        .join(DetectionDecision, DetectionDecision.id == DismissalReview.decision_id)
        .join(DetectionCandidate, DetectionCandidate.id == DismissalReview.candidate_id)
        .where(DismissalReview.week == monday)
        .order_by(DismissalReview.sampled_reason, DetectionDecision.decided_at)
    )
    data = [
        ReviewRead.model_validate(
            _dismissal(decision, candidate)
            | {
                "id": review.id,
                "week": review.week,
                "sampled_reason": review.sampled_reason,
                "verdict": review.verdict,
                "expected_rule": review.expected_rule,
                "reviewer": review.reviewer,
                "note": review.note,
                "reviewed_at": review.reviewed_at,
            }
        )
        for review, decision, candidate in rows
    ]
    return APIResponse(success=True, data=data)


@router.post("/reviews/{review_id}", response_model=APIResponse[dict[str, str]])
async def review_dismissal(
    review_id: uuid.UUID, body: ReviewVerdictIn, session: Session, current_user: SignedIn
) -> APIResponse[dict[str, str]]:
    """Mark a sampled dismissal correct, or "should have been an incident" (with why)."""
    try:
        review = await record_verdict(
            session,
            review_id,
            verdict=body.verdict,
            note=body.note,
            expected_rule=body.expected_rule,
            actor=AuditActor.user(current_user.email),
        )
    except LookupError as exc:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND, code="REVIEW_NOT_FOUND", message=str(exc)
        ) from exc
    except ReviewError as exc:
        raise AppError(
            status_code=HTTP_422,
            code="NOTE_REQUIRED",
            message=str(exc),
        ) from exc
    return APIResponse(success=True, data={"id": str(review.id), "verdict": body.verdict})
