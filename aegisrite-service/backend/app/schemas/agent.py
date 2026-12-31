import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.common import Reason

# no_model: it calls a model but none is linked, so only its fallback decides (story M-05).
AgentStatus = Literal["running", "no_model", "degraded", "not_deployed", "planned"]


class DetectionModeRead(BaseModel):
    product: str
    environment: str
    mode: str


class AgentRead(BaseModel):
    """An agent on the registry (BR-AGT-01). Its pauses are in GET /agents/{key}/controls."""

    key: str
    name: str
    identity: str
    kind: str
    autonomy_max: str
    status: AgentStatus
    last_heartbeat_at: datetime | None
    decisions_24h: int
    description: str
    triggered_by: str
    tools: list[str]
    guardrails: list[str]
    # Whether it calls a model, and which one an Admin linked to it (story M-05). The console
    # shows the model dropdown only where uses_model is true.
    uses_model: bool = False
    ai_model_id: uuid.UUID | None = None
    ai_model: str | None = None
    # The SDLC Service agents' rules for the model dropdown: only models marked fit for coding
    # (Planner, QA, Coder), and a model other than this agent's (the Reviewer: the Coder's).
    requires_coding_fit: bool = False
    must_differ_from: str | None = None
    # Warnings about the agent's model link (the Reviewer using the Coder's model); saving is
    # never blocked by them.
    warnings: list[str] = []
    # The Detect agent's mode in each environment (off, shadow or live); None for the others.
    modes: list[DetectionModeRead] | None = None


class DetectionModeIn(BaseModel):
    """The Detect agent's mode in one environment, set by an Admin."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["off", "shadow", "live"]
    reason: Reason


class AgentRunRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    capability: str
    product: str
    environment: str
    incident_id: uuid.UUID | None
    trigger: str
    status: str
    outcome: str | None
    started_at: datetime
    ended_at: datetime
    trace_id: str | None


class AgentStepRead(BaseModel):
    """One step of a run: digests of what it read and produced, and (B2) the model's reasoning,
    redacted and cut to 2,000 characters; null where no model answer is behind the step."""

    model_config = ConfigDict(from_attributes=True)

    seq: int
    step_type: str
    input_digest: str | None
    output_digest: str | None
    latency_ms: int
    policy_outcome: str | None
    rationale: str | None


class AgentRunDetail(AgentRunRead):
    """A run with its steps, in order."""

    steps: list[AgentStepRead]


class KillswitchRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    on: bool
    reason: str
    changed_by: str
    changed_at: datetime


class ReasonIn(BaseModel):
    """Governance changes always carry a reason, written to the audit ledger (BR-GOV-02)."""

    reason: Reason


class KillswitchReleased(BaseModel):
    killswitch: KillswitchRead
    # Held incidents asked to re-evaluate, highest priority first (BR-GOV-04).
    incidents_signalled: int


class AgentScopeIn(ReasonIn):
    """Where a pause applies (BR-AGT-03): everywhere, one product, or one environment."""

    product: str | None = Field(default=None, max_length=64)
    environment: str | None = Field(default=None, max_length=32)

    @model_validator(mode="after")
    def _environment_needs_product(self) -> "AgentScopeIn":
        if self.environment and not self.product:
            raise ValueError("an environment scope needs its product")
        return self


class AgentControlRead(BaseModel):
    """An agent's controls in one scope. Null product or environment means all of them."""

    product: str | None
    environment: str | None
    paused: bool
    forced_shadow: bool
    allow_list: list[str]
    updated_by: str
    updated_at: datetime


class PauseResult(BaseModel):
    control: AgentControlRead
    incidents_signalled: int = 0
