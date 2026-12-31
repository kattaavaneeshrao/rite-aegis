"""The AI models screen under Agents (story M-05). API keys are written, never read."""

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from app.ai.models import ModelIn
from app.schemas.common import Reason


class ModelKindRead(BaseModel):
    """A kind of model server, with what the console suggests for it."""

    label: str
    family: str  # open_source or hosted
    url_placeholder: str
    model_placeholder: str
    structured_output: str
    hint: str


class ApiKeyRead(BaseModel):
    set: bool
    hint: str


class AIModelRead(BaseModel):
    id: uuid.UUID
    name: str
    kind: str
    family: str
    base_url: str
    model: str
    api_key: ApiKeyRead
    timeout_seconds: int
    answer_timeout_seconds: int
    max_input_chars: int
    outside_network: bool
    structured_output: str
    # Fit to be the SDLC Service's Planner, QA test writer or Coder.
    fit_for_coding: bool
    # The test it passed before it was last saved.
    last_test: dict[str, Any]
    # The agents linked to it.
    used_by: list[str]
    # E.g. the Reviewer and the Coder using the same model; saving is never blocked by them.
    warnings: list[str] = []
    updated_by: str
    updated_at: datetime


class AIModelWrite(ModelIn):
    reason: Reason
    # A new API key; left out, the saved one is kept.
    api_key: str | None = Field(default=None, min_length=1, max_length=4000)
    clear_api_key: bool = False


class TestRead(BaseModel):
    __test__ = False  # not a pytest class

    ok: bool
    detail: str
    latency_ms: int


class AIModelSaved(BaseModel):
    model: AIModelRead
    test: TestRead
    warnings: list[str] = []


class ReasonBody(BaseModel):
    reason: Reason


class FitForCodingIn(BaseModel):
    """Mark a model fit, or no longer fit, for coding."""

    fit_for_coding: bool
    reason: Reason


class AgentModelIn(BaseModel):
    """The model an agent calls; null leaves it without one (its fallback decides)."""

    model_id: uuid.UUID | None
    reason: Reason
