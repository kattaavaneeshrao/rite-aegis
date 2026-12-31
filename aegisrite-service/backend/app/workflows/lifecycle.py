"""How detections and gate decisions move an incident (implementation guide 7).

Pure functions without I/O, shared by ingestion, the workflow and its activities so they all
agree, and testable without Core.
"""

from collections.abc import Mapping
from typing import Any

# What a held incident waits for. The first three are signal names on IncidentWorkflow.
WAIT_KILLSWITCH = "killswitch_released"
WAIT_AGENT = "agent_resumed"
WAIT_SECURITY_HOLD = "hold_released"
WAIT_RETRY = "retry"
# A failed action: people act. Nothing is re-evaluated and the quiet window doesn't close it.
WAIT_PEOPLE = "people"

# What a proposal leads to (ProposeResult.next_step). Approval and execution need the
# environment's `planning.execute` flag (decision E1).
NEXT_NONE = "none"
NEXT_REQUEST_APPROVAL = "request_approval"
NEXT_RUN = "run"
# The checks a person's approval satisfies (decision E2). Check 5 isn't one of them.
APPROVABLE_CHECKS = (6, 7, 8)

# How an ActionWorkflow ends (ActionOutcome.result).
ACTION_VERIFIED = "verified"
ACTION_FAILED = "failed"
ACTION_REFUSED = "refused"
ACTION_PRECONDITION_FAILED = "precondition_failed"
ACTION_REJECTED = "rejected"
ACTION_EXPIRED = "expired"
ACTION_CANCELLED = "cancelled"
ACTION_ENTITY_BUSY = "entity_busy"
ACTION_NOT_EXECUTABLE = "not_executable"
ACTION_RESULTS = (
    ACTION_VERIFIED,
    ACTION_FAILED,
    ACTION_REFUSED,
    ACTION_PRECONDITION_FAILED,
    ACTION_REJECTED,
    ACTION_EXPIRED,
    ACTION_CANCELLED,
    ACTION_ENTITY_BUSY,
    ACTION_NOT_EXECUTABLE,
)
APPROVAL_TO_ACTION_RESULT = {
    "rejected": ACTION_REJECTED,
    "expired": ACTION_EXPIRED,
    "cancelled": ACTION_CANCELLED,
}

_SIGNAL_WAITS = {
    "killswitch": WAIT_KILLSWITCH,
    "agent_paused": WAIT_AGENT,
    "security_hold": WAIT_SECURITY_HOLD,
}
# Holds caused by Aegis not knowing enough (kill switch unreadable, gate unavailable, bad
# input) are retried on these delays, the last one repeating.
RETRY_DELAYS_SECONDS = (60, 120, 300, 900)
# Holds that wait for a release signal are also re-checked this often, in case a release
# happened while the incident was being evaluated and its signal was missed.
SIGNAL_RECHECK_SECONDS = 900

_OUTCOMES = {
    "RUN": "would_run",
    "NEEDS_APPROVAL": "would_request_approval",
    "NO_ACTION": "no_automatic_action",
    "HOLD": "held",
}


def grouping_key(product: str, environment: str, rule: str, entity: str) -> str:
    return f"{product}:{environment}:{rule}:{entity}"


def incident_workflow_id(product: str, environment: str, rule: str, entity: str) -> str:
    """Deterministic, so a repeat detection signals the open incident (TRD 6.9, decision D6)."""
    return f"incident:{grouping_key(product, environment, rule, entity)}"


def actions_task_queue(product: str) -> str:
    """Actions run on their own queue per product, apart from incidents (TRD 7.2, E8)."""
    return f"{product.lower()}.actions"


def detection_task_queue(product: str) -> str:
    """Detection runs on its own queue per product, so a slow model never delays incidents (G7)."""
    return f"{product.lower()}.detection"


def detection_workflow_id(product: str, environment: str, group_key: str) -> str:
    """Candidates with the same group key are decided by one workflow (detection plan 7.1)."""
    return f"detect:{product}:{environment}:{group_key}"


def solutions_task_queue(product: str) -> str:
    """The solution step runs on its own queue per product, so a slow model never delays
    incidents or approvals (story 22, G25)."""
    return f"{product.lower()}.solutions"


def solution_workflow_id(incident_id: str, trigger: str) -> str:
    return f"solution:{incident_id}:{trigger}"


def chat_workflow_id(incident_id: str, seq: int) -> str:
    """One chat turn, answering the person's message `seq` (story 27a)."""
    return f"chat:{incident_id}:{seq}"


def action_workflow_id(incident_id: str, attempt: int) -> str:
    return f"action:{incident_id}:{attempt}"


def idempotency_key(incident_id: str, attempt: int) -> str:
    """Sent to the product with every call of one attempt (TRD 6.9)."""
    return f"action:{incident_id}:{attempt}"


def approval_workflow_id(approval_id: str) -> str:
    return f"approval:{approval_id}"


def wait_for(outcome: str, reason: str) -> str | None:
    if outcome != "HOLD":
        return None
    return _SIGNAL_WAITS.get(reason, WAIT_RETRY)


def next_step_for(outcome: str, check: int, *, may_execute: bool) -> str:
    """Whether a proposal goes on to approval or execution (Phase 2)."""
    if not may_execute:
        return NEXT_NONE
    if outcome == "NEEDS_APPROVAL" and check in APPROVABLE_CHECKS:
        return NEXT_REQUEST_APPROVAL
    if outcome == "RUN":
        return NEXT_RUN
    return NEXT_NONE


def is_component_down(diagnostic_pack: Mapping[str, Any] | None) -> bool:
    """Whether the incident is a System Map component that stopped answering its probe."""
    probe = (diagnostic_pack or {}).get("probe")
    return isinstance(probe, dict) and probe.get("kind") == "component_down"


def incident_state_for(outcome: str, *, component_down: bool = False) -> str:
    """After a proposal: held, or logged only. Approval and execution set their own states.
    A component that is down stays Open even with no automatic action: a person needs to look,
    and it closes when the component answers again."""
    if outcome == "HOLD":
        return "HELD"
    return "OPEN" if component_down else "LOGGED_ONLY"


def incident_outcome_for(outcome: str, would_be_outcome: str | None) -> str:
    """The incident's outcome in plain terms. In Shadow it is what would have happened."""
    effective = would_be_outcome if outcome == "SHADOW" and would_be_outcome else outcome
    return _OUTCOMES[effective]


def recheck_delay_seconds(wait: str, retry_attempt: int) -> int:
    if wait == WAIT_RETRY:
        index = min(max(retry_attempt, 1), len(RETRY_DELAYS_SECONDS)) - 1
        return RETRY_DELAYS_SECONDS[index]
    return SIGNAL_RECHECK_SECONDS
