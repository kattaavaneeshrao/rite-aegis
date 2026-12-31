"""The dismissal log and its weekly review, as the API shows them (story 15)."""

import uuid
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field


class DismissalRead(BaseModel):
    """A candidate the Detect agent called noise, with why."""

    candidate_id: str
    product: str
    environment: str
    kind: str
    component: str | None
    entity: str | None
    first_seen: datetime
    decided_at: datetime
    decided_by: str
    confidence: float | None
    reasoning: str
    line: str  # the latest evidence line
    lines: int


class ReviewRead(DismissalRead):
    id: uuid.UUID
    week: date
    sampled_reason: Literal["low_confidence", "random"]
    verdict: Literal["correct", "should_have_been_incident"] | None
    expected_rule: str | None
    reviewer: str | None
    note: str | None
    reviewed_at: datetime | None


class ReviewVerdictIn(BaseModel):
    verdict: Literal["correct", "should_have_been_incident"]
    # Required for "should have been an incident": it becomes the evaluation case's source.
    note: str | None = Field(default=None, max_length=2000)
    # The known fault it was, when the reviewer knows (e.g. F03).
    expected_rule: str | None = Field(default=None, pattern=r"^[A-Za-z][0-9]{2}$")
