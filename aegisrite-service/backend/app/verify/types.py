"""Values the incident workflow and Verify's activities pass: plain dataclasses of standard-library
types, so Core's workflow sandbox can load them and its default converter can carry them."""

from dataclasses import dataclass, field
from typing import Any

# VerifyResult.next, and `incident_verifications.next`.
NEXT_RESOLVED = "resolved"
NEXT_RETRY_DIAGNOSE = "retry_diagnose"
NEXT_WAITING_FOR_PEOPLE = "waiting_for_people"
# VerifyResult.state besides the verification's own: Verify's pause switch is on, so nothing ran.
STATE_PAUSED = "paused"
MAX_ATTEMPTS = 2


@dataclass(frozen=True)
class StartVerifyRequest:
    """The product reported the incident's action worked, or (Phase 6) a person merged its code
    fix's pull request: start verifying it. A code fix has no action run: `action_run_id` is empty
    and `work_item_id` names the SDLC work item."""

    incident_id: str
    action_run_id: str = ""
    work_item_id: str = ""


@dataclass(frozen=True)
class VerifyStarted:
    # False when the incident has closed meanwhile: nothing to verify.
    started: bool
    verification_id: str = ""
    attempt: int = 1
    window_seconds: int = 0


@dataclass(frozen=True)
class VerifyRequest:
    """Run the checks of a started verification, and apply what follows."""

    incident_id: str
    verification_id: str


@dataclass(frozen=True)
class VerifyResult:
    # verified, failed, paused (Verify's switch is on: nothing was run) or closed (the incident
    # ended while it waited).
    state: str
    attempt: int = 1
    # resolved, retry_diagnose or waiting_for_people; "" when nothing follows.
    next: str = ""
    # For retry_diagnose: what Diagnose is told about the attempt that did not work.
    failed_attempt: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CancelVerifyRequest:
    """The window ended early: the incident was closed or taken by a person."""

    incident_id: str
    verification_id: str
    reason: str


@dataclass(frozen=True)
class DraftFixRequest:
    """Draft the fix record of a verified, resolved incident."""

    incident_id: str
    verification_id: str
