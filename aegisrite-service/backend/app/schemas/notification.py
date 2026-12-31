import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict


class DeliveryRead(BaseModel):
    """One message to one Teams or Email box (app.notifications.poller)."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    event_id: str
    incident_id: uuid.UUID
    product: str
    environment: str
    kind: str
    channel: str
    box_id: str
    status: str
    attempts: int
    last_error: str | None
    created_at: datetime
    sent_at: datetime | None
    next_attempt_at: datetime | None
