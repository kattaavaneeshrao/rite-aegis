"""Test run rows: what each sandbox run reported, and the cached baseline."""

from __future__ import annotations

import uuid

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.models.tables import Repository, Revision, TestRun, WorkItem


async def cached_base(
    session: AsyncSession, work_item_id: uuid.UUID, base_commit: str, plan: dict[str, JsonValue]
) -> TestRun | None:
    """The latest finished base run of this item at this commit with this exact plan, or None."""
    return await session.scalar(
        sa.select(TestRun)
        .where(
            TestRun.work_item_id == work_item_id,
            TestRun.side == "base",
            TestRun.base_commit == base_commit,
            TestRun.status == "finished",
            TestRun.plan == plan,
        )
        .order_by(TestRun.finished_at.desc())
        .limit(1)
    )


async def latest_revision_number(session: AsyncSession, work_item_id: uuid.UUID) -> int | None:
    """The number of the item's newest accepted revision, or None if it has none."""
    return await session.scalar(
        sa.select(sa.func.max(Revision.number)).where(Revision.work_item_id == work_item_id)
    )


async def build_override_of(session: AsyncSession, work_item_id: uuid.UUID) -> dict[str, JsonValue] | None:
    """The build override of the item's repository, if there is one."""
    return await session.scalar(
        sa.select(Repository.build_override)
        .join(WorkItem, WorkItem.repository_id == Repository.id)
        .where(WorkItem.id == work_item_id)
    )


async def set_build_plan(session: AsyncSession, work_item_id: uuid.UUID, plan: dict[str, JsonValue]) -> None:
    """Record the plan the tester detected on the item (a plain update: the plan is not part of the item's state machine)."""
    await session.execute(sa.update(WorkItem).where(WorkItem.id == work_item_id).values(build_plan=plan))


async def latest_run(session: AsyncSession, work_item_id: uuid.UUID, side: str) -> TestRun | None:
    """The item newest test run of one side (base or work), or None."""
    return await session.scalar(
        sa.select(TestRun)
        .where(TestRun.work_item_id == work_item_id, TestRun.side == side)
        .order_by(TestRun.finished_at.desc())
        .limit(1)
    )


async def latest_of_side(session: AsyncSession, work_item_id: uuid.UUID, side: str) -> TestRun | None:
    """The newest finished run of one side of the item, or None."""
    return await session.scalar(
        sa.select(TestRun)
        .where(TestRun.work_item_id == work_item_id, TestRun.side == side, TestRun.status == "finished")
        .order_by(TestRun.finished_at.desc())
        .limit(1)
    )
