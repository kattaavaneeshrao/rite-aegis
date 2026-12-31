"""What the Oversight and Audit schedules are started with and answer (plain dataclasses, so Core
can carry them)."""

from dataclasses import dataclass

# Whose decision a review is about, in words, by the review's `agent`.
DECISION_OWNER = {
    "detect": "Detect's detection decision",
    "diagnose": "Diagnose's diagnosis",
    "planning": "Planning's plan",
    "gate": "the decision gate's answer",
    "verify": "Verify's result",
    "person": "a person's decision",
}


@dataclass(frozen=True)
class ReviewTick:
    """What one pass of the Oversight schedule did, and why when it did less than it could."""

    reviewed: int
    # Decisions read into the queue in this pass.
    queued: int
    # Decisions still waiting for a review after it.
    backlog: int
    # reviewed | idle | paused | no_model | capped | unavailable
    status: str
    detail: str = ""


@dataclass(frozen=True)
class AuditReviewRequest:
    # Who asked; None for the schedule.
    requested_by: str | None = None
    reason: str | None = None
