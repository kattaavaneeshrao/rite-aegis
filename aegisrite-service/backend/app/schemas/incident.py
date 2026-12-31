import re
import uuid
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, computed_field

from app.core.agent_keys import canonical_agent_key
from app.schemas.common import OptionalReason, Reason

# Entities become part of the incident's workflow id, so keep them to plain identifiers.
ENTITY_PATTERN = r"^[A-Za-z0-9_.$#-]{1,128}$"
_NOT_ENTITY = re.compile(r"[^A-Za-z0-9_.$#-]")


def entity_name(*names: str | None) -> str:
    """The first name given, as an entity: ENTITY_PATTERN allows no '/' or space, so the name of a
    probed box ('map/ritesync-ui') becomes 'map-ritesync-ui'. 'unknown' when none is given."""
    for name in names:
        if name and name.strip():
            return _NOT_ENTITY.sub("-", name.strip())[:128]
    return "unknown"


Category = Literal[
    "false_positive", "self_cleared", "fixed_manually", "duplicate", "not_actionable"
]
# How an incident's detection was decided (detection plan 8.1, decision G14).
Classification = Literal["known_fault", "new_anomaly"]
DecidedBy = Literal["agent", "fallback", "api"]
Priority = Literal["CRITICAL", "HIGH", "MEDIUM", "LOW"]
MAX_EVIDENCE_LINES = 20


class IncidentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    incident_key: str
    source_event_id: str
    rule_id: str
    product: str
    environment: str
    entity: str
    title: str
    summary: str
    priority: str
    tier: str
    status: str
    outcome: str
    close_reason: str | None
    diagnostic_pack: dict[str, Any]
    detection_count: int
    first_seen_at: datetime
    last_seen_at: datetime
    closed_at: datetime | None
    created_at: datetime
    updated_at: datetime
    # How the detection was decided (story 04): by the Detect agent, the fallback, or a
    # detection event posted to the API. Classification and confidence come from the first two.
    classification: str | None = None
    confidence: float | None = None
    reasoning: str | None = None
    decided_by: str = "api"
    # Who an incident no known fault explains was routed to (story 23).
    owner: str | None = None
    owner_contact: str | None = None
    # A short title from the diagnosis, once there is one; `title` stays the detection's own.
    display_title: str | None = None
    # Why a LOGGED_ONLY incident got no plan, in a sentence (the detail route fills it in).
    logged_only_reason: str | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def detection_title(self) -> str:
        """The title the detection gave, kept when `display_title` replaces it on screen."""
        return self.title

    @computed_field  # type: ignore[prop-decorator]
    @property
    def duration_seconds(self) -> int:
        """From first seen to closed, or to now while open (BR-INC-01)."""
        end = self.closed_at or datetime.now(UTC)
        return max(int((end - self.first_seen_at).total_seconds()), 0)


class StormMemberRead(BaseModel):
    """One incident a storm row folds in: the component it is about and how often it was seen."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    rule_id: str
    entity: str
    title: str
    # The diagnosis's title once there is one, as for any incident.
    display_title: str | None = None
    status: str
    priority: str
    detection_count: int
    first_seen_at: datetime
    last_seen_at: datetime


class IncidentListItem(IncidentRead):
    """A list row, with whether its resolution record still needs categorising (D5)."""

    needs_review: bool = False
    # The latest Oversight watch of a code fix (watching, closed, reopened, flagged) and when its
    # seven days end; empty for an incident no code fix resolved.
    watch_status: str | None = None
    watch_until: datetime | None = None
    # How often it was seen (detection_count; first and last seen are above) and the count per
    # hour over the last 24 hours, oldest first, for the sparkline.
    occurrences: int = 1
    occurrence_series: list[int] = Field(default_factory=list)
    # With group=storm, a storm row carries the incidents it folded in and their components.
    members: list[StormMemberRead] = Field(default_factory=list)
    affected_components: list[str] = Field(default_factory=list)


class EvidenceIn(BaseModel):
    """One log line behind a detection, with what identifies it (detection plan 8.4)."""

    model_config = ConfigDict(extra="forbid")

    time: AwareDatetime
    line: str = Field(..., min_length=1, max_length=4000)
    level: str | None = Field(default=None, max_length=16)
    component: str | None = Field(default=None, max_length=128)
    request_id: str | None = Field(default=None, max_length=128)
    signal_id: str | None = Field(default=None, max_length=64)


class DetectionEventIn(BaseModel):
    event_id: str = Field(..., min_length=3, max_length=64)
    # Required: Aegis monitors many applications (decision G37), so nothing defaults to one.
    rule_id: str = Field(..., min_length=2, max_length=32)
    # Product and environment keys from the registry; matched case-insensitively.
    product: str = Field(..., min_length=1, max_length=64)
    environment: str = Field(..., min_length=1, max_length=32)
    # What the rule fired on, such as a table. Repeats on the same entity group together.
    entity: str = Field(..., pattern=ENTITY_PATTERN)
    summary: str = Field(..., min_length=5, max_length=255)
    diagnostic_pack: dict[str, Any] = Field(default_factory=dict)
    # When the fault was observed; defaults to when Aegis received the event.
    occurred_at: AwareDatetime | None = None
    # The log lines behind the detection, shown on the incident with time and request id.
    evidence: list[EvidenceIn] = Field(default_factory=list, max_length=MAX_EVIDENCE_LINES)
    # Set by the Detection workflow (story 08) and the agent (story 12); a detection posted by a
    # person or a script leaves them empty and is recorded as decided by the API.
    classification: Classification | None = None
    confidence: float | None = Field(default=None, ge=0, le=1)
    reasoning: str | None = Field(default=None, max_length=2000)
    decided_by: DecidedBy = "api"
    # Replaces the rule's default priority, e.g. impact-based priority for U01 (G9).
    priority: Priority | None = None
    # The candidates this detection was decided from (story 08).
    candidate_ids: list[str] = Field(default_factory=list, max_length=100)
    # Open as Suspected (story 11, G10). A confidence below SUSPECTED_CONFIDENCE_BELOW also
    # opens it as Suspected.
    suspected: bool = False
    # Raised during a storm (story 13): the product's U02 summary lists it, and its "opened"
    # notification is left to the summary's.
    storm: bool = False


class DetectionAccepted(BaseModel):
    """The event was handed to its incident workflow, which records the incident."""

    event_id: str
    workflow_id: str
    grouping_key: str


class IncidentEventRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    seq: int
    type: str
    occurred_at: datetime
    actor: str
    actor_type: str
    data: dict[str, Any]


class WouldBeRead(BaseModel):
    outcome: str
    check: int
    reason: str


class DecisionRead(BaseModel):
    id: uuid.UUID
    decision_seq: int
    agent_key: str
    action_code: str | None
    entity: str
    phase: str
    outcome: str
    check_no: int
    reason: str
    would_be: WouldBeRead | None
    policy_version: str
    input: dict[str, Any] | None
    input_digest: str | None
    evaluated_at: datetime
    latency_ms: int
    # Whether the plan fits the incident, as the Planning agent's model judged it (R-01).
    fit: dict[str, Any] | None = None
    # Aegis v2 B4: Planning's answer and the round it belongs to (see PlanRoundRead).
    plan_kind: str | None = None
    code_change: str | None = None
    no_plan_reason: str | None = None
    fit_score: float | None = None
    tier: str | None = None
    round: int = 1
    instruction: str | None = None

    @classmethod
    def from_row(cls, row: Any) -> "DecisionRead":
        """From an ActionDecision, nesting the would-be result (decision D3)."""
        would_be = (
            WouldBeRead(
                outcome=row.would_be_outcome, check=row.would_be_check, reason=row.would_be_reason
            )
            if row.would_be_outcome is not None
            else None
        )
        return cls(
            id=row.id,
            decision_seq=row.decision_seq,
            # Decisions recorded before the v2 rename keep their old key; show the current one.
            agent_key=canonical_agent_key(row.agent_key),
            action_code=row.action_code,
            entity=row.entity,
            phase=row.phase,
            outcome=row.outcome,
            check_no=row.check_no,
            reason=row.reason,
            would_be=would_be,
            policy_version=row.policy_version,
            input=row.input,
            input_digest=row.input_digest,
            evaluated_at=row.evaluated_at,
            latency_ms=row.latency_ms,
            fit=row.fit,
            plan_kind=row.plan_kind,
            code_change=row.code_change,
            no_plan_reason=row.no_plan_reason,
            fit_score=row.fit_score,
            tier=row.tier,
            round=row.round,
            instruction=row.instruction,
        )


class PlanStepRead(BaseModel):
    code: str
    name: str | None = None
    parameters: dict[str, Any] = Field(default_factory=dict)
    preview: str | None = None
    # What the gate said about this step.
    outcome: str | None = None


class PlanRoundRead(BaseModel):
    """One plan Planning proposed (Aegis v2 B4), oldest first. `round` is 1 for the first plan
    and counts each re-plan a person's rejection asked for; `instruction` is what that person
    said, which this round answers."""

    round: int
    decision_id: uuid.UUID
    decision_seq: int
    plan_kind: Literal["action_plan", "code_change_needed", "no_plan"]
    steps: list[PlanStepRead]
    code_change: str | None
    no_plan_reason: str | None
    fit_score: float | None
    tier: str | None
    instruction: str | None
    outcome: str
    fit: dict[str, Any] | None = None
    created_at: datetime

    @classmethod
    def from_row(cls, row: Any) -> "PlanRoundRead":
        steps = [
            PlanStepRead(
                code=str(step.get("code", "")),
                name=step.get("name"),
                parameters=dict(step.get("parameters") or {}),
                preview=(step.get("preview") if isinstance(step.get("preview"), str) else None),
                outcome=step.get("outcome"),
            )
            for step in (row.plan or [])
            if isinstance(step, dict)
        ]
        return cls(
            round=row.round,
            decision_id=row.id,
            decision_seq=row.decision_seq,
            plan_kind=row.plan_kind or ("action_plan" if steps else "no_plan"),
            steps=steps,
            code_change=row.code_change,
            no_plan_reason=row.no_plan_reason,
            fit_score=row.fit_score,
            tier=row.tier,
            instruction=row.instruction,
            outcome=row.outcome,
            fit=row.fit,
            created_at=row.evaluated_at,
        )


class ResolutionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    incident_id: uuid.UUID
    rule_code: str
    entity: str
    resolution_type: str
    action_code: str | None
    outcome: str
    verified: bool
    shadow: bool
    close_reason: str
    review_status: str
    category: str | None
    category_note: str | None
    categorised_by: str | None
    categorised_at: datetime | None
    knowledge_eligible: bool
    opened_at: datetime
    closed_at: datetime
    time_to_close_seconds: int


class CloseIncidentIn(BaseModel):
    reason: Reason


class CloseAccepted(BaseModel):
    incident_id: uuid.UUID
    status: Literal["closing"] = "closing"


class ConfirmIncidentIn(BaseModel):
    """Confirm a Suspected incident (story 11). The reason is optional."""

    reason: OptionalReason = None


class DismissIncidentIn(BaseModel):
    """Dismiss a Suspected incident as a false positive (story 11). Why is required: it becomes
    the resolution record's note."""

    reason: Reason


class ReproposeIn(BaseModel):
    """Ask for another proposal (G28): a person's request, so a reason."""

    reason: Reason


class ManualIn(BaseModel):
    """Do it myself (a reason) or Done (what was done): a person's words for the record."""

    reason: Reason


class ManualAccepted(BaseModel):
    incident_id: uuid.UUID
    status: Literal["taking", "closing"]


class ProposalAccepted(BaseModel):
    incident_id: uuid.UUID
    status: Literal["proposing"]


class MuteErrorsIn(BaseModel):
    """Mute the error patterns an incident was raised from: why is required (audited, and the
    note of a Suspected incident's dismissal)."""

    reason: Reason


class MutedPatternRead(BaseModel):
    component: str
    template_id: str
    template: str


class MutedErrorsRead(BaseModel):
    incident_id: uuid.UUID
    patterns: list[MutedPatternRead]
    # A Suspected incident is dismissed with the same reason.
    dismissed: bool


class SuspectedAccepted(BaseModel):
    incident_id: uuid.UUID
    status: Literal["confirming", "dismissing"]


class CategoriseIn(BaseModel):
    category: Category
    note: str | None = Field(default=None, max_length=2000)
    # Required when the record was already categorised and the category changes.
    reason: OptionalReason = None
