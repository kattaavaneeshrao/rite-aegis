"""Screenshots of the app built from a work item's base and change, and the preview profile they are taken with."""

from __future__ import annotations

import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.models.tables import Repository, Screenshot, WorkItem


async def preview_of(session: AsyncSession, work_item_id: uuid.UUID) -> dict[str, JsonValue] | None:
    """The preview profile of the item's repository, if there is one."""
    return await session.scalar(
        sa.select(Repository.preview)
        .join(WorkItem, WorkItem.repository_id == Repository.id)
        .where(WorkItem.id == work_item_id)
    )


async def add_all(session: AsyncSession, rows: Sequence[Screenshot]) -> None:
    """Store a side's screenshots."""
    session.add_all(rows)


async def list_for_work_item(session: AsyncSession, work_item_id: uuid.UUID) -> list[Screenshot]:
    """Every screenshot of an item, oldest first, without the images themselves."""
    rows = await session.scalars(
        sa.select(Screenshot)
        .options(defer(Screenshot.png))
        .where(Screenshot.work_item_id == work_item_id)
        .order_by(Screenshot.created_at, Screenshot.side, Screenshot.ordinal)
    )
    return list(rows.all())


async def png_of(session: AsyncSession, work_item_id: uuid.UUID, screenshot_id: uuid.UUID) -> bytes | None:
    """The image of one of the item's screenshots, or None (no such screenshot, or none was taken)."""
    return await session.scalar(
        sa.select(Screenshot.png).where(
            Screenshot.id == screenshot_id, Screenshot.work_item_id == work_item_id
        )
    )
