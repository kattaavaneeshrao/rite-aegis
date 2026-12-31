"""The work item's inbox: outside signals kept until its graph takes them."""

from __future__ import annotations

import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.models.tables import InboxSignal


async def keep(
    session: AsyncSession, work_item_id: uuid.UUID, signal: dict[str, JsonValue], now: datetime
) -> InboxSignal:
    """Keep one signal for the item (in the caller's transaction)."""
    row = InboxSignal(work_item_id=work_item_id, signal=signal, received_at=now)
    session.add(row)
    await session.flush()
    return row


async def since(
    session: AsyncSession, work_item_id: uuid.UUID, after_id: int
) -> list[tuple[int, dict[str, JsonValue]]]:
    """The item's signals after `after_id`, oldest first, with their ids (reading them changes nothing)."""
    rows = await session.execute(
        sa.select(InboxSignal.id, InboxSignal.signal)
        .where(InboxSignal.work_item_id == work_item_id, InboxSignal.id > after_id)
        .order_by(InboxSignal.id)
    )
    return [(row.id, row.signal) for row in rows]


async def change_request_waiting(session: AsyncSession, work_item_id: uuid.UUID) -> bool:
    """True when a change request came in after the item's newest CI result: the Supervisor acts on it (or already
    did, sending the item back to coding), so another one would rework the same change twice."""
    kind = InboxSignal.signal["kind"].astext
    newest_ci = (
        sa.select(sa.func.coalesce(sa.func.max(InboxSignal.id), 0))
        .where(InboxSignal.work_item_id == work_item_id, kind == "ci")
        .scalar_subquery()
    )
    found = await session.scalar(
        sa.select(InboxSignal.id)
        .where(
            InboxSignal.work_item_id == work_item_id,
            kind == "changes_requested",
            InboxSignal.id > newest_ci,
        )
        .limit(1)
    )
    return found is not None


async def mark_taken(session: AsyncSession, ids: list[int], now: datetime) -> None:
    """Record when the graph first read these signals (in the caller's transaction). The graph itself keeps which
    signals it has by id (`inbox_after` in its state), so this is for people reading the inbox."""
    if not ids:
        return
    await session.execute(
        sa.update(InboxSignal)
        .where(InboxSignal.id.in_(ids), InboxSignal.taken_at.is_(None))
        .values(taken_at=now)
    )
