"""The `data` of each event type, as sent to the client (the contract documents these)."""

from __future__ import annotations

from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, model_validator

from aegis_sdlc.core.domain import EventType, RejectionReason, Stage
from aegis_sdlc.core.json_types import JsonValue


class _Data(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AcceptedData(_Data):
    """`accepted`: nothing beyond the envelope."""


class RejectedData(_Data):
    """`rejected`: intake refused the item."""

    reason: RejectionReason
    detail: str


class NeedsInfoData(_Data):
    """`needs_info`: a stage needs an answer. `reminder` is true for a repeat of an unanswered question."""

    question_id: str
    question: str
    stage: Stage
    reminder: bool


class NotReproducibleData(_Data):
    """`not_reproducible`: the problem could not be reproduced; the item ends as `NOT_REPRODUCIBLE`."""

    reason: str


class EnvironmentIssueData(_Data):
    """`environment_issue`: Pre QA reproduced the problem, but the environment is at fault; the item waits for a person."""

    summary: str
    suggested_fix: str | None
    evidence: str
    # where Pre QA reproduced it (`deployed`, `sandbox (app down)`, `code (app down, not runnable)`) and, when the
    # deployed app did not answer at all, what it found (`deployed_commit`, `commit_source`, `started_in_sandbox`, `likely_causes`)
    reproduced_on: str | None = None
    app_down: dict[str, JsonValue] | None = None


class PrOpenedData(_Data):
    """`pr_opened`: the pull request exists."""

    pr_url: str
    pr_number: int
    branch: str


class DoneData(_Data):
    """`done`: CI is green on the pull request. `summary` holds `pre_qa`, `plan`, `change_summary`, `files`, `scan_notes` and `result`."""

    pr_url: str | None
    summary: dict[str, JsonValue]


class ReworkData(_Data):
    """`rework`: the item goes back to coding in `round`. `details` depends on `cause`."""

    round: int
    cause: Literal["test_failures", "scanner_blockers", "review_blockers", "ci_red", "changes_requested"]
    details: dict[str, JsonValue]


class MergedData(_Data):
    """`merged`: a person merged the pull request."""

    pr_url: str | None
    merged_by: str
    summary: dict[str, JsonValue]


class ClosedData(_Data):
    """`closed`: the item ended without a merge, in one of two shapes.

    A person closed the pull request (`pr_url`, `closed_by`), or confirmed the environment is fixed after
    `environment_issue` (`reason` `environment_resolved`, `by`).
    """

    pr_url: str | None = None
    closed_by: str | None = None
    reason: Literal["environment_resolved"] | None = None
    by: str | None = None

    @model_validator(mode="after")
    def check_one_shape(self) -> Self:
        pull_request = self.closed_by is not None and self.reason is None and self.by is None
        environment = (
            self.reason == "environment_resolved"
            and self.by is not None
            and self.closed_by is None
            and self.pr_url is None
        )
        if not (pull_request or environment):
            raise ValueError("closed data has either pr_url and closed_by, or reason and by")
        return self


class FailedData(_Data):
    """`failed`: the item ended without a pull request to merge."""

    reason: Literal[
        "rounds_exhausted",
        "stage_failed",
        "stage_error",
        "cancelled",
        "no_answer",
        "ci_timeout",
        "deploy_not_confirmed",
        "post_qa_retry_exhausted",
    ]
    detail: str


class DeployedData(_Data):
    """`deployed`: the deployment check found that the app runs the merged commit."""

    head_sha: str
    evidence: str


class PostQaFailedData(_Data):
    """`post_qa_failed`: Post QA did not verify the deployed app; the item is planned again in `round`."""

    round: int
    details: str


class ResolvedData(_Data):
    """`resolved`: Post QA verified the deployed app; `summary` holds what the item recorded along the way.

    The rest starts Oversight's 7-day watch: the Pre QA `error_signature`, the deployed commit (`merge_sha`), when the
    deployment was confirmed (`deployed_at`, ISO 8601 UTC) and the pull request.
    """

    evidence: str
    summary: dict[str, JsonValue]
    error_signature: str
    merge_sha: str | None
    deployed_at: str | None
    pr_url: str | None


class RevertOpenedData(_Data):
    """`revert_opened`: a person asked to revert the merged fix and the revert pull request is open on the code host.

    Nothing merges it here: a person reviews and merges it on the host.
    """

    pr_url: str
    pr_number: int


# `stage`, `step` (0 for a note about the run itself), `tool`, `outcome` (`ok`, `refused`, `format`, `finish`, `start`,
# `finished`, `max_steps`, ...) and `summary`: the model's one-line thought, redacted, at most 200 characters.
class StepData(_Data):
    """`step`: one summarised step of a stage's agent loop; no prompt, reply, tool argument or tool output is in it."""

    stage: Stage
    step: int
    tool: str | None
    outcome: str
    summary: str


EVENT_DATA: dict[EventType, type[BaseModel]] = {
    EventType.ACCEPTED: AcceptedData,
    EventType.REJECTED: RejectedData,
    EventType.NEEDS_INFO: NeedsInfoData,
    EventType.NOT_REPRODUCIBLE: NotReproducibleData,
    EventType.ENVIRONMENT_ISSUE: EnvironmentIssueData,
    EventType.PR_OPENED: PrOpenedData,
    EventType.DONE: DoneData,
    EventType.REWORK: ReworkData,
    EventType.MERGED: MergedData,
    EventType.DEPLOYED: DeployedData,
    EventType.POST_QA_FAILED: PostQaFailedData,
    EventType.RESOLVED: ResolvedData,
    EventType.CLOSED: ClosedData,
    EventType.FAILED: FailedData,
    EventType.REVERT_OPENED: RevertOpenedData,
    EventType.STEP: StepData,
}
