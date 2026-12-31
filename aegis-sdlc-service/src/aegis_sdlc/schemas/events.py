"""The event as it is stored in the outbox, delivered to the webhook and listed by the API."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel

from aegis_sdlc.core.domain import EventType
from aegis_sdlc.core.json_types import JsonValue


class ClientReference(BaseModel):
    """The client's own ids, so it can match the event without a lookup."""

    incident_id: str
    approval_id: str


class EventEnvelope(BaseModel):
    """One event. `event_id` is a ULID: it sorts by time and is the `jti` of the delivery token."""

    event_id: str
    type: EventType
    work_item_id: str
    client_reference: ClientReference
    occurred_at: datetime
    round: int
    data: dict[str, JsonValue]
