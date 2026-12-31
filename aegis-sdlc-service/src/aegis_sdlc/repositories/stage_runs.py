"""Stage run queries."""

from __future__ import annotations

import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_sdlc.core.domain import StageRunStatus
from aegis_sdlc.models.tables import StageRun


async def get_fresh(session: AsyncSession, stage_run_id: uuid.UUID, *, lock: bool = False) -> StageRun | None:
    """Return the run as the database has it now (not a cached copy), optionally row-locked."""
    query = sa.select(StageRun).where(StageRun.id == stage_run_id)
    if lock:
        query = query.with_for_update()
    return await session.scalar(query.execution_options(populate_existing=True))


async def work_item_id_of(session: AsyncSession, stage_run_id: uuid.UUID) -> uuid.UUID | None:
    """Return the id of the run's work item, or None for an unknown run."""
    return await session.scalar(sa.select(StageRun.work_item_id).where(StageRun.id == stage_run_id))


async def finished_for_item(session: AsyncSession, work_item_id: uuid.UUID) -> list[StageRun]:
    """Return the item's runs that ended with a result, oldest first."""
    rows = await session.scalars(
        sa.select(StageRun)
        .where(
            StageRun.work_item_id == work_item_id,
            StageRun.status.in_([StageRunStatus.SUCCEEDED.value, StageRunStatus.FAILED.value]),
            StageRun.result.is_not(None),
        )
        .order_by(StageRun.dispatched_at, StageRun.id)
    )
    return list(rows.all())


async def claim_lost_dispatch(session: AsyncSession, cutoff: datetime, now: datetime) -> list[uuid.UUID]:
    """Return ids of runs still waiting to start since before `cutoff`, and mark them dispatched now.

    Moving `dispatched_at` forward means a run is re-sent at most once per cutoff interval, however
    long it legitimately waits in the queue. Rows another transaction holds are skipped.
    """
    ids = list(
        (
            await session.scalars(
                sa.select(StageRun.id)
                .where(StageRun.status == StageRunStatus.DISPATCHED.value, StageRun.dispatched_at < cutoff)
                .order_by(StageRun.dispatched_at)
                .with_for_update(skip_locked=True)
            )
        ).all()
    )
    if ids:
        await session.execute(sa.update(StageRun).where(StageRun.id.in_(ids)).values(dispatched_at=now))
    return ids


async def running_past_deadline(session: AsyncSession, now: datetime) -> list[uuid.UUID]:
    """Return ids of running runs whose deadline has passed."""
    rows = await session.scalars(
        sa.select(StageRun.id)
        .where(StageRun.status == StageRunStatus.RUNNING.value, StageRun.deadline_at < now)
        .order_by(StageRun.deadline_at)
    )
    return list(rows.all())
