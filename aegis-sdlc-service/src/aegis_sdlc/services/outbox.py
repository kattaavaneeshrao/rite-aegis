"""Transactional outbox: events are written with the state change, delivered afterwards."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from aegis_sdlc.core.domain import EventType
from aegis_sdlc.core.ids import new_ulid
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.models.tables import WorkItem, WorkItemEvent
from aegis_sdlc.schemas.events import ClientReference, EventEnvelope


async def emit(
    session: AsyncSession,
    item: WorkItem,
    event_type: EventType,
    data: dict[str, JsonValue],
    *,
    now: datetime | None = None,
) -> WorkItemEvent:
    """Add an event to the outbox inside the caller's transaction.

    The stored payload is the exact body the webhook will receive. The caller commits, and only
    then enqueues `events.deliver(event_id)`, so a rolled-back change never announces itself.

    Args:
        session: Session whose transaction also holds the state change.
        item: The work item the event is about.
        event_type: What happened.
        data: Event-specific details.
        now: Event time; defaults to the current time (UTC).

    Returns:
        The new, flushed outbox row.
    """
    moment = now or datetime.now(UTC)
    envelope = EventEnvelope(
        event_id=new_ulid(),
        type=event_type,
        work_item_id=str(item.id),
        client_reference=ClientReference(incident_id=item.incident_id, approval_id=item.approval_id),
        occurred_at=moment,
        round=item.round,
        data=data,
    )
    event = WorkItemEvent(
        event_id=envelope.event_id,
        work_item_id=item.id,
        client_id=item.client_id,
        type=event_type.value,
        payload=envelope.model_dump(mode="json"),
        occurred_at=moment,
        next_attempt_at=moment,
    )
    session.add(event)
    await session.flush()
    return event
