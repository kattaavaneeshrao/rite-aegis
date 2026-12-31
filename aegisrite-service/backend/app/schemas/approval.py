import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, StringConstraints, model_validator
from pydantic_core import PydanticCustomError

from app.schemas.common import OptionalReason, Reason

ApprovalState = Literal["pending", "approved", "rejected", "expired", "cancelled"]


class ApprovalRead(BaseModel):
    """An approval request, with what the approver needs to decide (BR-APR-01)."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    incident_id: uuid.UUID
    product: str
    environment: str
    action_code: str
    entity: str
    parameters: dict[str, Any]
    # The exact call that runs if approved.
    preview: dict[str, Any]
    # Every step the approval covers, in order (story 21, G22); null before plans.
    plan: list[dict[str, Any]] | None = None
    # Whether the plan fits the incident, as the Planning agent's model judged it (R-01):
    # a doubtful plan is why an auto-tier fault waits for a person.
    fit: dict[str, Any] | None = None
    gate_check: int
    gate_reason: str
    precondition_ok: bool | None
    precondition_reason: str | None
    precondition_checked_at: datetime | None
    requested_by: str
    raised_by: str | None
    requested_at: datetime
    state: ApprovalState
    decided_by: str | None
    decided_at: datetime | None
    decision_reason: str | None
    # Aegis v2 B4: what the person who rejected it told Planning to do next.
    decision_instruction: str | None = None
    escalate_at: datetime
    escalated_at: datetime | None
    expires_at: datetime
    # From the incident, for lists.
    incident_key: str | None = None
    incident_title: str | None = None
    priority: str | None = None
    # Story 28: the fault (null for an unclassified anomaly) and the solution shown, in a line.
    rule_id: str | None = None
    solution_summary: str | None = None
    solution_source: str | None = None


class ApprovalDecisionIn(BaseModel):
    """Approving or rejecting needs a reason (BRD 6.5)."""

    reason: Reason


class ApprovalRejectIn(BaseModel):
    """Rejecting needs a reason, or an instruction for Planning (which then stands as the
    reason). With an instruction, Planning plans again, and the new plan goes through the gate
    and a person once more (after three rounds it waits for people)."""

    reason: OptionalReason = None
    instruction: Annotated[
        str | None, StringConstraints(strip_whitespace=True, min_length=3, max_length=1000)
    ] = None

    @model_validator(mode="after")
    def _says_something(self) -> "ApprovalRejectIn":
        if not (self.reason or "").strip() and not self.instruction:
            raise PydanticCustomError(
                "reason_or_instruction", "give a reason, or an instruction for Planning"
            )
        if self.reason is not None and 0 < len(self.reason) < 3:
            raise PydanticCustomError("reason_too_short", "the reason needs at least 3 characters")
        return self

    @property
    def effective_reason(self) -> str:
        if (self.reason or "").strip():
            return (self.reason or "").strip()
        return f"Rejected with an instruction for Planning: {self.instruction}"[:500]


class ApprovalDecided(BaseModel):
    """The approval after a decision. `settled` is false when the decision was accepted but
    not yet recorded; the approval then shows it within moments."""

    approval: ApprovalRead
    settled: bool


class ActionRunRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    incident_id: uuid.UUID
    attempt: int
    # Which step of the plan (story 21).
    step: int = 0
    approval_id: uuid.UUID | None
    action_code: str
    product: str
    environment: str
    entity: str
    parameters: dict[str, Any]
    idempotency_key: str
    status: str
    reason: str | None
    pre_execution_decision_id: uuid.UUID | None
    call_attempted_at: datetime | None
    execution_id: str | None
    started_at: datetime | None
    finished_at: datetime | None
    detail: dict[str, Any] | None
    note: str | None
    created_at: datetime
