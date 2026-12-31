"""Values passed between the candidates consumer, DetectionWorkflow and its activities.

Plain dataclasses of standard-library types, so Core's sandbox can load them and its default
converter can carry them.
"""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class CandidateRef:
    candidate_id: str
    product: str
    environment: str
    group_key: str


@dataclass(frozen=True)
class DetectionInput:
    product: str
    # The workflow ends after this long without a new candidate in its group.
    idle_seconds: int
    # How long the Detect agent may take before the fallback decides (G7).
    agent_timeout_seconds: int
    pending: list[CandidateRef] = field(default_factory=list)


@dataclass(frozen=True)
class AgentVerdict:
    """What the Detect agent decided (story 12), or why it didn't."""

    available: bool
    reason: str  # why it didn't decide, when it didn't: paused, not deployed, unavailable: ...
    outcome: str | None = None  # known_fault, new_anomaly, noise
    rule_code: str | None = None
    entity: str | None = None
    priority: str | None = None
    confidence: float | None = None
    reasoning: str | None = None
    # The candidate's evidence lines it relied on, by signal id (checked to be the candidate's).
    evidence_ids: list[str] = field(default_factory=list)
    # The solution for the incident (G18, G19): the catalog's workaround, or the agent's own
    # when no catalog fault fits. `citations` are the catalog items and passages it came from.
    solution: str | None = None
    solution_source: str | None = None  # catalog or agent
    citations: list[str] = field(default_factory=list)
    # What the decision should say about its inputs: kb unavailable, lines flagged as injection.
    knowledge_note: str | None = None
    flagged_lines: list[str] = field(default_factory=list)
    model: str | None = None


@dataclass(frozen=True)
class DecideRequest:
    candidate: CandidateRef
    verdict: AgentVerdict


@dataclass(frozen=True)
class DecisionResult:
    outcome: str  # known_fault, new_anomaly, noise, pending, refused
    decided_by: str  # agent or fallback
    reason: str
    incident_workflow_id: str | None = None
