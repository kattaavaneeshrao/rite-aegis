"""Values passed between ingestion, the incident workflow and its activities.

Plain dataclasses of standard-library types, so Core's workflow sandbox can load them and its
default converter can carry them. Times are ISO 8601 strings in UTC.
"""

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Detection:
    """One detection event, already validated against the registry and redacted."""

    event_id: str
    product: str
    environment: str
    rule: str
    entity: str
    summary: str
    diagnostic_pack: dict[str, Any]
    occurred_at: str
    actor: str
    actor_type: str
    # Phase 3, story 04. Defaults keep detections already in flight readable.
    classification: str | None = None
    confidence: float | None = None
    reasoning: str | None = None
    decided_by: str = "api"
    priority: str | None = None
    candidate_ids: list[str] = field(default_factory=list)
    # Story 11 (G10): opened as Suspected; nothing is proposed until a person confirms it.
    suspected: bool = False
    # Story 13: raised during a storm; the U02 summary's notification stands for it.
    storm: bool = False


@dataclass(frozen=True)
class IncidentRef:
    # None when the detection was already recorded (a redelivered event): nothing to do.
    incident_id: str | None
    grouping_window_seconds: int
    # Story 11: the incident was opened as Suspected.
    suspected: bool = False
    # Aegis v2 B3: how long Planning waits for Diagnose (DIAGNOSE_SECONDS); 0 = the workflow's own.
    diagnose_seconds: int = 0


@dataclass(frozen=True)
class RepeatRequest:
    incident_id: str
    detection: Detection


@dataclass(frozen=True)
class ProposeRequest:
    incident_id: str
    # Numbered by the workflow, so a retried activity never records a decision twice.
    decision_seq: int
    # A person asked for this solution version's recommended plan: it is proposed at tier
    # `approve`, and that person can't approve it (G30). None for the rule's own plan.
    solution_version: int | None = None
    requested_by: str | None = None
    requested_by_type: str = "user"
    reason: str | None = None
    # Who caused it, when a person did (G30): "confirmed" a Suspected incident, "asked" for a
    # new proposal, or asked for a solution's plan ("solution"). "" for the system's own.
    caused_by: str = ""
    # Aegis v2 B4 (workflow.patched "planning-v2"): Planning answers with an action plan, a code
    # change needed or no plan. `round` is 1 for the first plan and counts each re-plan a
    # rejection's `instruction` asked for. False keeps the earlier proposal for old histories.
    planning_v2: bool = False
    round: int = 1
    instruction: str | None = None


@dataclass(frozen=True)
class ProposeResult:
    # False when nothing was decided: proposals are switched off for this environment, or
    # the incident closed meanwhile. The other fields are then empty.
    recorded: bool
    outcome: str
    check: int
    reason: str
    # What the incident waits for before it is evaluated again; None when it isn't held.
    wait: str | None
    # Phase 2: what happens next. "request_approval" or "run" start an ActionWorkflow; only
    # when the environment may execute (lifecycle.NEXT_*).
    next_step: str = "none"
    # Aegis v2 B4: action_plan, code_change_needed or no_plan.
    plan_kind: str = "action_plan"


@dataclass(frozen=True)
class PlanningStopRequest:
    """Planning stops after its last round: a person's instruction can't send it back again."""

    incident_id: str
    round: int
    actor: str
    instruction: str


@dataclass(frozen=True)
class ReplanRequest:
    """A person rejected a plan with an instruction: Planning plans again (round `round`)."""

    actor: str
    actor_type: str
    reason: str
    instruction: str
    round: int


@dataclass(frozen=True)
class CloseRequest:
    """Payload of the `close_requested` signal (decision D4). `recovered`: the signals service
    closing the incident of a component that answers its probe again (`down_seconds` is how
    long it was down); `reason` then says so in words."""

    actor: str
    actor_type: str
    reason: str
    recovered: bool = False
    down_seconds: int = 0


@dataclass(frozen=True)
class ConfirmRequest:
    """Payload of the `confirm` signal: a person confirmed a Suspected incident (story 11)."""

    actor: str
    actor_type: str
    reason: str


@dataclass(frozen=True)
class PlanRequest:
    """Payload of the `propose_solution_plan` signal: a person asks for a solution's
    recommended plan to be proposed (the request the solution can't make itself)."""

    actor: str
    actor_type: str
    version: int
    reason: str


@dataclass(frozen=True)
class ProposalRequest:
    """Payload of the `repropose` signal: a person asks for another proposal, as after a
    rejection (G28). They become its requester and can't approve it (G30)."""

    actor: str
    actor_type: str
    reason: str


@dataclass(frozen=True)
class ConfirmIncidentRequest:
    incident_id: str
    actor: str
    actor_type: str
    reason: str


@dataclass(frozen=True)
class TakeManuallyRequest:
    """A person takes the incident on to do by hand (story 29, G31)."""

    incident_id: str
    actor: str
    actor_type: str
    reason: str


@dataclass(frozen=True)
class DiagnoseTimeoutRequest:
    """Planning went ahead before Diagnose finished (Aegis v2 B3): note it on the timeline."""

    incident_id: str
    trigger: str
    waited_seconds: int


@dataclass(frozen=True)
class CloseIncidentRequest:
    incident_id: str
    close_reason: str
    actor: str
    actor_type: str
    reason: str
    recovered: bool = False
    down_seconds: int = 0


@dataclass(frozen=True)
class IncidentState:
    """Everything the workflow needs to carry across continue-as-new."""

    incident_id: str
    grouping_window_seconds: int
    decision_seq: int
    wait: str | None
    retry_attempt: int
    quiet_until: str
    # Phase 2. The product picks the actions task queue; attempts number ActionWorkflows.
    product: str = ""
    action_attempt: int = 0
    # Story 11: Suspected, so waiting for a person before anything is proposed.
    suspected: bool = False
    # Story 29 (G31): a person is doing it by hand.
    in_hand: bool = False
    # Aegis v2 B3: Planning's wait for Diagnose, in seconds (0: the workflow's default).
    diagnose_seconds: int = 0
    # Aegis v2 B4: the round of the latest plan (1 for the first).
    plan_round: int = 1
    # Aegis v2 Phase 6: the code fix outcomes already handled ("<work item>:<kind>"), so a
    # continue-as-new does not forget them and a repeated signal is still ignored.
    code_fix_seen: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class IncidentWorkflowInput:
    # Detections carried over from a previous run that closed while they arrived.
    pending: list[Detection] = field(default_factory=list)
    # Set when the same incident continues as new because its history grew long.
    resume: IncidentState | None = None


@dataclass(frozen=True)
class ResolveRequest:
    """Resolve an incident whose action ran and was verified."""

    incident_id: str
    action_run_id: str


# --- Approvals (TRD 6.3) ---


@dataclass(frozen=True)
class ApprovalWorkflowInput:
    approval_id: str
    # Nobody here may decide: whoever requested the action and whoever raised the incident.
    barred: list[str]
    escalate_after_seconds: int
    expire_after_seconds: int


@dataclass(frozen=True)
class ApprovalDecision:
    """Payload of the `decision` signal. The API has checked the decider's role, recent
    sign-in and reason; the workflow checks again that they aren't barred."""

    approve: bool
    actor: str
    reason: str
    # Aegis v2 B4: a rejection's instruction for Planning.
    instruction: str = ""


@dataclass(frozen=True)
class RecordDecisionRequest:
    approval_id: str
    decision: ApprovalDecision


@dataclass(frozen=True)
class ApprovalStateChange:
    approval_id: str
    reason: str


@dataclass(frozen=True)
class ApprovalOutcome:
    # pending, approved, rejected, expired or cancelled.
    state: str
    decided_by: str | None
    reason: str
    instruction: str = ""


# --- Actions (TRD 6.3, 6.4, 6.9) ---


@dataclass(frozen=True)
class ActionRequest:
    """Input of an ActionWorkflow: run one step of the incident's plan, attempt `attempt`."""

    incident_id: str
    attempt: int
    # The proposal decision that led here.
    decision_seq: int
    needs_approval: bool
    # Story 21 (G22): which step of the proposal's plan, from 0. A later step runs under the
    # approval the plan got at step 0. Defaults keep actions already in flight readable.
    step: int = 0
    approval_id: str | None = None


@dataclass(frozen=True)
class PrepareResult:
    # ready, entity_busy (another action holds the entity) or not_executable.
    status: str
    reason: str
    action_run_id: str | None = None
    approval: ApprovalWorkflowInput | None = None
    max_runtime_seconds: int = 0
    # Story 21: how many steps the plan has, and the approval that covers them.
    steps: int = 1
    approval_id: str | None = None


@dataclass(frozen=True)
class ActionRunRef:
    action_run_id: str


@dataclass(frozen=True)
class ExecuteResult:
    # started, refused, precondition_failed or failed.
    status: str
    reason: str
    # For a refusal, what the incident waits for before it is evaluated again.
    wait: str | None = None
    execution_id: str | None = None


@dataclass(frozen=True)
class PollResult:
    # running, succeeded or failed, as the product reports it.
    status: str


@dataclass(frozen=True)
class FinishActionRequest:
    action_run_id: str
    # One of lifecycle.ACTION_RESULTS.
    result: str
    reason: str
    wait: str | None = None


@dataclass(frozen=True)
class ActionOutcome:
    """What an ActionWorkflow ends with, for the incident to act on."""

    result: str
    reason: str
    wait: str | None = None
    action_run_id: str | None = None
    # For a rejection: who rejected it.
    decided_by: str | None = None
    # Story 21 (G22): the step that ran, of how many, and the plan's approval. The incident
    # starts the next step after a verified one, and resolves after the last.
    step: int = 0
    steps: int = 1
    approval_id: str | None = None
    # For a rejection: the instruction the person gave Planning (Aegis v2 B4).
    instruction: str = ""
