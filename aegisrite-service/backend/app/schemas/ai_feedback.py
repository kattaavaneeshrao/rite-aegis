import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Subject = Literal["diagnosis", "fix", "code_review"]


class AiFeedbackIn(BaseModel):
    """A thumbs up or down on the diagnosis (ref: its version), the fix or the code review
    (ref: the pull request number, when there is one), with an optional one-line reason."""

    subject: Subject
    verdict: Literal["up", "down"]
    reason: str | None = Field(default=None, max_length=300)
    ref: str | None = Field(default=None, max_length=64)


class AiFeedbackRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    incident_id: uuid.UUID
    subject: Subject
    agent_key: str
    ref: str | None
    verdict: Literal["up", "down"]
    reason: str | None
    given_by: str
    given_at: datetime


class ThumbsDown(BaseModel):
    reason: str
    given_by: str
    given_at: datetime
    incident_id: uuid.UUID
    subject: Subject


class AccuracyWindow(BaseModel):
    up: int
    down: int
    # Percentage of thumbs up, 0 to 100; null when nobody has voted in the window.
    percent_up: float | None


class AgentAccuracy(BaseModel):
    agent_key: str
    name: str
    days_30: AccuracyWindow
    days_90: AccuracyWindow
    latest_down: list[ThumbsDown]
