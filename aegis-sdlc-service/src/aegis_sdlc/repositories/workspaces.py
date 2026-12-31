"""Workspace rows."""

from __future__ import annotations

import uuid
from collections.abc import Collection
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_sdlc.core.domain import TERMINAL_STATUSES
from aegis_sdlc.models.tables import WorkItem, Workspace


async def get(session: AsyncSession, work_item_id: uuid.UUID) -> Workspace | None:
    """Return the item's workspace row, fresh from the database, or None."""
    return await session.scalar(
        sa.select(Workspace)
        .where(Workspace.work_item_id == work_item_id)
        .execution_options(populate_existing=True)
    )


async def insert_if_missing(session: AsyncSession, work_item_id: uuid.UUID) -> None:
    """Claim the item's workspace row; a concurrent claim leaves the first one in place."""
    await session.execute(
        insert(Workspace)
        .values(work_item_id=work_item_id)
        .on_conflict_do_nothing(index_elements=["work_item_id"])
    )


async def set_base_commit(session: AsyncSession, work_item_id: uuid.UUID, base_commit: str) -> None:
    """Record the commit `base/` is at."""
    await session.execute(
        sa.update(Workspace).where(Workspace.work_item_id == work_item_id).values(base_commit=base_commit)
    )


async def mark_released(session: AsyncSession, work_item_id: uuid.UUID, now: datetime) -> bool:
    """Mark the row released. Returns False if there is no live row."""
    result = await session.execute(
        sa.update(Workspace)
        .where(Workspace.work_item_id == work_item_id, Workspace.released_at.is_(None))
        .values(released_at=now)
        .returning(Workspace.work_item_id)
    )
    return result.first() is not None


async def unreleased_of_ended_items(session: AsyncSession, ended_before: datetime) -> list[uuid.UUID]:
    """Items in a terminal status since before `ended_before` whose workspace is not released."""
    rows = await session.scalars(
        sa.select(Workspace.work_item_id)
        .join(WorkItem, WorkItem.id == Workspace.work_item_id)
        .where(
            Workspace.released_at.is_(None),
            WorkItem.status.in_([s.value for s in TERMINAL_STATUSES]),
            WorkItem.updated_at < ended_before,
        )
    )
    return list(rows.all())


async def live_among(session: AsyncSession, ids: Collection[uuid.UUID]) -> set[uuid.UUID]:
    """Of these ids, the ones with an unreleased workspace row."""
    rows = await session.scalars(
        sa.select(Workspace.work_item_id).where(
            Workspace.work_item_id.in_(list(ids)), Workspace.released_at.is_(None)
        )
    )
    return set(rows.all())
