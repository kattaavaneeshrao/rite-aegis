"""What people do with Oversight's reviews, and the counts the console shows (Aegis v2 B7).

A person marks a review `agreed` or `disagreed` once; both go in the audit ledger. A disagreement
(a false alarm, or a sound decision flagged) is what the Audit agent weighs in its interval review.
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.agent_keys import OVERSIGHT
from app.core.config import settings
from app.core.errors import AppError
from app.detection.activities import agent_paused
from app.models.agent import Agent, AgentControl
from app.models.oversight import OversightReview
from app.models.product import Environment, Product
from app.oversight.review import queue_size
from app.repositories.audit_repo import AuditRepository
from app.schemas.audit import AuditActor
from app.schemas.auth import CurrentUser


async def mark_review(
    session: AsyncSession,
    review_id: uuid.UUID,
    verdict: str,
    note: str | None,
    user: CurrentUser,
    *,
    now: datetime | None = None,
) -> OversightReview:
    """Record what the person thinks of the review: `agreed` or `disagreed`. Once only."""
    now = now or datetime.now(UTC)
    review = await session.get(OversightReview, review_id, with_for_update=True)
    if review is None:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="REVIEW_NOT_FOUND",
            message="There is no such Oversight review",
        )
    if review.human_verdict is not None:
        raise AppError(
            status_code=status.HTTP_409_CONFLICT,
            code="ALREADY_MARKED",
            message=(
                f"{review.human_by or 'Someone'} already marked this review {review.human_verdict}"
            ),
            # The console names who it was from these details.
            details={
                "human_by": review.human_by,
                "human_verdict": review.human_verdict,
                "human_at": review.human_at.isoformat() if review.human_at else None,
            },
        )
    note = (note or "").strip() or None
    review.human_verdict, review.human_by, review.human_at, review.human_note = (
        verdict,
        user.email,
        now,
        note,
    )
    payload: dict[str, Any] = {
        "review_id": str(review.id),
        "verdict": review.verdict,
        "agent": review.agent,
        "decision_kind": review.decision_kind,
        "incident_ref": review.incident_ref,
        "human_verdict": verdict,
    }
    await AuditRepository(session).append_block(
        "OVERSIGHT_REVIEW_AGREED" if verdict == "agreed" else "OVERSIGHT_REVIEW_DISAGREED",
        payload,
        actor=AuditActor.user(user.email),
        target_type="oversight_review",
        target_id=str(review.id),
        reason=note or f"Marked the {review.verdict} review {verdict}",
    )
    await session.commit()
    return review


async def oversight_paused(session: AsyncSession, product: str | None) -> bool:
    """Whether the Oversight agent reviews nothing: paused in every environment (of the product,
    or of every product), which includes a pause that covers all of them."""
    everywhere = await session.scalar(
        select(AgentControl.paused)
        .join(Agent, Agent.id == AgentControl.agent_id)
        .where(
            Agent.key == OVERSIGHT,
            AgentControl.product_id.is_(None),
            AgentControl.environment_id.is_(None),
        )
    )
    if everywhere:
        return True
    stmt = select(Product.key, Environment.key).join(
        Environment, Environment.product_id == Product.id
    )
    if product is not None:
        stmt = stmt.where(Product.key == product)
    environments = list((await session.execute(stmt)).all())
    if not environments:
        return False
    for key, environment in environments:
        if not await agent_paused(session, OVERSIGHT, key, environment):
            return False
    return True


async def summarise(
    session: AsyncSession, product: str | None, *, now: datetime | None = None
) -> dict[str, Any]:
    """The counts the Oversight page opens with."""
    now = now or datetime.now(UTC)
    since = now - timedelta(hours=24)
    scope = [OversightReview.product == product] if product else []
    counts: dict[str, int] = dict(
        (
            await session.execute(
                select(OversightReview.verdict, func.count())
                .where(OversightReview.reviewed_at > since, *scope)
                .group_by(OversightReview.verdict)
            )
        )
        .tuples()
        .all()
    )
    unreviewed = await session.scalar(
        select(func.count())
        .select_from(OversightReview)
        .where(
            OversightReview.verdict == "serious",
            OversightReview.human_verdict.is_(None),
            *scope,
        )
    )
    agent = await session.scalar(select(Agent).where(Agent.key == OVERSIGHT))
    return {
        "backlog": await queue_size(session, product),
        "reviewed_24h": sum(counts.values()),
        "ok_24h": counts.get("ok", 0),
        "concern_24h": counts.get("concern", 0),
        "serious_24h": counts.get("serious", 0),
        "unreviewed_serious": int(unreviewed or 0),
        "cap_per_hour": settings.oversight_reviews_per_hour,
        "paused": await oversight_paused(session, product),
        "has_model": agent is not None and agent.ai_model_id is not None,
    }
