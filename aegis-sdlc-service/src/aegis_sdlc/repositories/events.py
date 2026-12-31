"""Outbox queries."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_sdlc.core.domain import EventType
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.models.tables import WorkItemEvent

# The oldest undelivered event of each work item, if it is due and not parked: a later event never overtakes an
# earlier one (a parked one included: the work item's later events wait behind it until it is replayed).
_DUE_HEADS = sa.text(
    """
    SELECT event_id FROM (
        SELECT DISTINCT ON (work_item_id) event_id, next_attempt_at, parked_at
        FROM work_item_events
        WHERE delivered_at IS NULL
        ORDER BY work_item_id, event_id
    ) AS heads
    WHERE next_attempt_at <= :now AND parked_at IS NULL
    ORDER BY next_attempt_at
    LIMIT :limit
    """
)


async def lock_for_delivery(session: AsyncSession, event_id: str) -> WorkItemEvent | None:
    """Return the event, row-locked, or None if it is missing or another deliverer holds it."""
    return await session.scalar(
        sa.select(WorkItemEvent).where(WorkItemEvent.event_id == event_id).with_for_update(skip_locked=True)
    )


async def has_earlier_undelivered(session: AsyncSession, event: WorkItemEvent) -> bool:
    """True if an older event of the same work item has not been delivered yet."""
    found = await session.scalar(
        sa.select(sa.literal(1)).where(
            WorkItemEvent.work_item_id == event.work_item_id,
            WorkItemEvent.event_id < event.event_id,
            WorkItemEvent.delivered_at.is_(None),
        )
    )
    return found is not None


async def next_due_of_same_item(session: AsyncSession, event_id: str, now: datetime) -> str | None:
    """The oldest undelivered, due event of the same work item as `event_id` (the next one in its order), or None."""
    return await session.scalar(
        sa.select(WorkItemEvent.event_id)
        .where(
            WorkItemEvent.work_item_id
            == sa.select(WorkItemEvent.work_item_id)
            .where(WorkItemEvent.event_id == event_id)
            .scalar_subquery(),
            WorkItemEvent.delivered_at.is_(None),
            WorkItemEvent.parked_at.is_(None),
            WorkItemEvent.next_attempt_at <= now,
        )
        .order_by(WorkItemEvent.event_id)
        .limit(1)
    )


async def park_item(session: AsyncSession, work_item_id: uuid.UUID, at: datetime) -> int:
    """Park every undelivered event of the work item; returns how many."""
    result = await session.execute(
        sa.update(WorkItemEvent)
        .where(
            WorkItemEvent.work_item_id == work_item_id,
            WorkItemEvent.delivered_at.is_(None),
            WorkItemEvent.parked_at.is_(None),
        )
        .values(parked_at=at)
    )
    assert isinstance(result, CursorResult)
    return result.rowcount


@dataclass(frozen=True)
class ParkedItem:
    """A work item whose events are parked: how many, since when, and why the oldest one failed."""

    work_item_id: uuid.UUID
    client_id: str
    events: int
    parked_at: datetime
    attempts: int
    last_error: str | None


async def parked_items(session: AsyncSession) -> list[ParkedItem]:
    """The work items with parked events, longest parked first."""
    rows = await session.execute(
        sa.text(
            """
            SELECT DISTINCT ON (work_item_id) work_item_id, client_id, parked_at, attempts, last_error,
                   count(*) OVER (PARTITION BY work_item_id) AS events
            FROM work_item_events
            WHERE delivered_at IS NULL AND parked_at IS NOT NULL
            ORDER BY work_item_id, event_id
            """
        )
    )
    found = [
        ParkedItem(r.work_item_id, r.client_id, r.events, r.parked_at, r.attempts, r.last_error) for r in rows
    ]
    return sorted(found, key=lambda p: p.parked_at)


async def replay_item(session: AsyncSession, work_item_id: uuid.UUID, now: datetime) -> int:
    """Un-park the work item's undelivered events, due now with fresh attempts; returns how many."""
    result = await session.execute(
        sa.update(WorkItemEvent)
        .where(WorkItemEvent.work_item_id == work_item_id, WorkItemEvent.delivered_at.is_(None))
        .values(parked_at=None, attempts=0, next_attempt_at=now)
    )
    assert isinstance(result, CursorResult)
    return result.rowcount


async def due_event_ids(session: AsyncSession, now: datetime, limit: int) -> list[str]:
    """Return up to `limit` ids of events ready for another delivery attempt."""
    return list((await session.scalars(_DUE_HEADS, {"now": now, "limit": limit})).all())


async def list_for_work_item(
    session: AsyncSession, client_id: str, work_item_id: uuid.UUID
) -> list[WorkItemEvent]:
    """Return one work item's events for this client, oldest first."""
    return list(
        (
            await session.scalars(
                sa.select(WorkItemEvent)
                .where(WorkItemEvent.client_id == client_id, WorkItemEvent.work_item_id == work_item_id)
                .order_by(WorkItemEvent.event_id)
            )
        ).all()
    )


async def list_for_client(
    session: AsyncSession, client_id: str, *, after: str | None, limit: int
) -> list[WorkItemEvent]:
    """Return the client's events after the given event id, oldest first."""
    query = sa.select(WorkItemEvent).where(WorkItemEvent.client_id == client_id)
    if after is not None:
        query = query.where(WorkItemEvent.event_id > after)
    return list((await session.scalars(query.order_by(WorkItemEvent.event_id).limit(limit))).all())


async def latest_data(
    session: AsyncSession, work_item_id: uuid.UUID, event_type: EventType
) -> dict[str, JsonValue] | None:
    """Return the `data` of the work item's most recent event of this type, or None."""
    payload = await session.scalar(
        sa.select(WorkItemEvent.payload)
        .where(WorkItemEvent.work_item_id == work_item_id, WorkItemEvent.type == event_type.value)
        .order_by(WorkItemEvent.event_id.desc())
        .limit(1)
    )
    data = payload.get("data") if payload is not None else None
    return data if isinstance(data, dict) else None


async def has_type(session: AsyncSession, work_item_id: uuid.UUID, event_type: EventType) -> bool:
    """True when the work item has an event of this type."""
    found = await session.scalar(
        sa.select(sa.literal(1))
        .where(WorkItemEvent.work_item_id == work_item_id, WorkItemEvent.type == event_type.value)
        .limit(1)
    )
    return found is not None
