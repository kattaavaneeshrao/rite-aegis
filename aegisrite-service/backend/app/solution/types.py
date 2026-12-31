"""Values SolutionWorkflow passes to its activity: plain dataclasses Core's converter carries."""

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class SolutionRequest:
    incident_id: str
    # Why it runs: the incident opened, or a person confirmed a Suspected one (G25), or Verify
    # found the fix did not work and sent the incident back (`verify_retry`, Aegis v2 B6).
    trigger: str = "opened"
    # Aegis v2 B6: for `verify_retry`, the attempt that did not work: {attempt, action_code,
    # window_seconds, failed_checks: [{name, detail}]}. Empty otherwise.
    failed_attempt: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SolutionOutcome:
    # False when nothing was drafted: the incident closed meanwhile, or is still Suspected.
    recorded: bool
    reason: str
    version: int | None = None
    # agent, catalog or unavailable (G27).
    source: str = ""
    # True when the model's draft failed validation twice (AC8); the catalog's is shown.
    rejected: bool = False


@dataclass(frozen=True)
class ChatTurnRequest:
    """One turn of talking the solution through (story 27a): answer the person's message."""

    incident_id: str
    message_id: str


@dataclass(frozen=True)
class ChatTurnOutcome:
    # False when there was nothing to answer: the incident closed, or the message was answered.
    replied: bool
    reason: str
    # The solution version the turn prepared, if it did.
    version: int | None = None
