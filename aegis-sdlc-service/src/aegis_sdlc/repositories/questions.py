"""Question queries."""

from __future__ import annotations

import uuid

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_sdlc.models.tables import Question


async def open_for_item(session: AsyncSession, work_item_id: uuid.UUID) -> Question | None:
    """Return the item's unanswered question, or None (there is at most one)."""
    return await session.scalar(
        sa.select(Question).where(Question.work_item_id == work_item_id, Question.answered_at.is_(None))
    )


async def latest_for_item(session: AsyncSession, work_item_id: uuid.UUID) -> Question | None:
    """Return the question asked most recently for the item, answered or not."""
    return await session.scalar(
        sa.select(Question)
        .where(Question.work_item_id == work_item_id)
        .order_by(Question.asked_at.desc(), Question.id)
        .limit(1)
    )


async def list_for_item(session: AsyncSession, work_item_id: uuid.UUID) -> list[Question]:
    """Return all the item's questions, oldest first."""
    rows = await session.scalars(
        sa.select(Question)
        .where(Question.work_item_id == work_item_id)
        .order_by(Question.asked_at, Question.id)
    )
    return list(rows.all())


async def open_questions(session: AsyncSession) -> list[Question]:
    """Return every unanswered question, oldest first."""
    rows = await session.scalars(
        sa.select(Question).where(Question.answered_at.is_(None)).order_by(Question.asked_at, Question.id)
    )
    return list(rows.all())
