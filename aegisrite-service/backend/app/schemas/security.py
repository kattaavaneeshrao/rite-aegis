import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class FindingEventRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    seq: int
    kind: str
    actor: str
    text: str | None
    at: datetime


class FindingRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    product: str
    environment: str
    detection: str
    subject: str
    severity: str
    title: str
    verdict: str
    facts: list[str]
    status: str
    assignee: str | None
    escalated: bool
    occurrences: int
    first_seen: datetime
    last_seen: datetime
    closed_at: datetime | None
    closed_by: str | None
    close_reason: str | None
    events: list[FindingEventRead] = []


class DecisionIn(BaseModel):
    """assign (text: who, yourself if left out), note (text), escalate, close or reopen (text:
    why)."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["assign", "note", "escalate", "close", "reopen"]
    text: str | None = Field(default=None, max_length=1000)


class CheckRead(BaseModel):
    environment: str
    detection: str
    name: str
    description: str
    # running, no_source, not_checked, failed; pending: not run there yet.
    state: str
    detail: str
    checked_at: datetime | None


class ActivityRead(BaseModel):
    finding_id: uuid.UUID
    environment: str
    title: str
    severity: str
    kind: str
    actor: str
    text: str | None
    at: datetime
