"""Values the incident workflow and the SDLC activities pass: plain dataclasses of standard-library
types, so Core's workflow sandbox can load them and its default converter can carry them."""

from dataclasses import dataclass

# CodeFixOutcome.kind: the pull request was merged (Verify checks the logs), or the work ended
# without a merge: closed unmerged, or failed (Planning is asked again).
OUTCOME_MERGED = "merged"
OUTCOME_ENDED = "ended"


@dataclass(frozen=True)
class CodeFixOutcome:
    """Payload of the `code_fix_outcome` signal: how an incident's code fix ended, as the SDLC
    Service's signed event said. Sent once per work item; the workflow ignores a repeat."""

    kind: str
    work_item_id: str
    # The service's event id, for the timeline and the logs.
    event_id: str
    # For `ended`: `closed` (the pull request was closed unmerged) or the failure reason
    # (`rounds_exhausted`, `stage_failed`, `stage_error`, `no_answer`, `ci_timeout`).
    reason: str = ""
    detail: str = ""
    pr_url: str | None = None
    # Who merged or closed it, as GitHub says.
    by: str = ""


@dataclass(frozen=True)
class ResolveCodeFixRequest:
    """Resolve an incident whose merged code fix Verify confirmed."""

    incident_id: str
    work_item_id: str


# --- Oversight's watch after a resolved fix (SDLC v5) ---


@dataclass(frozen=True)
class WatchRequest:
    """Input of `OversightWatchWorkflow`: the watch row (`sdlc_watches.id`) and the timing, fixed
    when the `resolved` event arrived so a later change of the settings does not move a watch
    already running."""

    watch_id: str
    watch_seconds: int
    check_seconds: int


@dataclass(frozen=True)
class WatchRef:
    """What the watch activities take: the watch row."""

    watch_id: str


@dataclass(frozen=True)
class WatchCheck:
    """One look for the error coming back."""

    recurred: bool
    summary: str


@dataclass(frozen=True)
class WatchEnd:
    """How a watch ended: `closed`, `reopened` or `flagged`."""

    watch_id: str
    status: str
