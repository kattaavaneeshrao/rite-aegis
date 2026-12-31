"""What a stage reports and what the outside world tells us, as two discriminated unions on `kind`.

`blockers`, `needs_info` and `failed` are shared by the stages that can produce them: the work
item's status says which stage spoke.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from aegis_sdlc.core.json_types import JsonValue


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Finding(_Model):
    """One problem found by a scanner or the reviewer."""

    source: str
    severity: Literal["blocker", "major", "minor", "info"]
    path: str | None = None
    line: int | None = None
    message: str


class PlanReady(_Model):
    kind: Literal["plan_ready"] = "plan_ready"
    plan: str
    reproducible: bool
    reason: str | None = None
    # the Coder's edit allow-list for this item (empty for a plan that predates the Planner stage)
    affected_files: list[str] = Field(default_factory=list)
    acceptance_criteria: list[str] = Field(default_factory=list)
    test_hint: str | None = None


class NeedsInfo(_Model):
    kind: Literal["needs_info"] = "needs_info"
    question: str


class Failed(_Model):
    kind: Literal["failed"] = "failed"
    reason: str


class TestWritten(_Model):
    __test__ = False  # not a pytest class, despite the name

    kind: Literal["test_written"] = "test_written"
    test_files: list[str]
    test_names: list[str] = Field(default_factory=list)
    expected_symptom: str = ""
    acceptance_checks: list[str] = Field(default_factory=list)
    # redacted failure output of the RED run, for the pull request's RED to GREEN evidence
    red_evidence: str = ""


class NotReproduced(_Model):
    kind: Literal["not_reproduced"] = "not_reproduced"
    reason: str


class AcceptanceCriterion(_Model):
    """One check the fix must satisfy; `read_only_checkable` says Post QA can test it on the deployed app with GET."""

    text: str
    read_only_checkable: bool = False


type ReproducedOn = Literal["deployed", "sandbox (app down)", "code (app down, not runnable)"]
REPRODUCED_DEPLOYED: ReproducedOn = "deployed"
REPRODUCED_SANDBOX: ReproducedOn = "sandbox (app down)"
REPRODUCED_CODE_ONLY: ReproducedOn = "code (app down, not runnable)"


class AppDownFacts(_Model):
    """What Pre QA found when the deployed app did not answer at all (app-down mode).

    `deployed_commit` is the version it diagnosed and `commit_source` says where that came from (`version URL`,
    `last deploy recorded by the service`, `head of the base branch`). `started_in_sandbox` is True when the
    same commit started fine in the sandbox. `likely_causes` are plain-language hints read from the log lines.
    """

    probe: str
    deployed_commit: str | None = None
    commit_source: str | None = None
    started_in_sandbox: bool | None = None
    sandbox_result: str = ""
    likely_causes: list[str] = Field(default_factory=list)


class Reproduced(_Model):
    """Pre QA reproduced the reported problem. `cause` says whether the code or the environment is at fault.

    `reproduced_on` says where: the deployed app, a sandbox started on the deployed commit because the app was
    down, or the code alone (the app was down and could not be run). It is None when there was no app to try.
    """

    kind: Literal["reproduced"] = "reproduced"
    cause: Literal["code", "environment"]
    evidence: str
    steps: list[str] = Field(default_factory=list)
    summary: str = ""
    suggested_fix: str | None = None
    error_signature: str = ""
    acceptance_criteria: list[AcceptanceCriterion] = Field(default_factory=list)
    reproduced_on: ReproducedOn | None = None
    app_down: AppDownFacts | None = None


class Deployed(_Model):
    kind: Literal["deployed"] = "deployed"
    head_sha: str
    evidence: str


class NotDeployed(_Model):
    kind: Literal["not_deployed"] = "not_deployed"
    reason: str


class NotYet(_Model):
    """The deployment check is not satisfied yet: run it again after the poll interval.

    `since` is when the first check ran (ISO 8601, UTC): the deadline counts from it.
    """

    kind: Literal["not_yet"] = "not_yet"
    waiting_for: str
    since: str


class Verified(_Model):
    kind: Literal["verified"] = "verified"
    evidence: str


class NotVerified(_Model):
    kind: Literal["not_verified"] = "not_verified"
    details: str


class ChangeReady(_Model):
    kind: Literal["change_ready"] = "change_ready"
    summary: str
    files: list[str]


class Passed(_Model):
    kind: Literal["passed"] = "passed"
    summary: str


class TestsFailed(_Model):
    __test__ = False

    kind: Literal["tests_failed"] = "tests_failed"
    new_failures: list[str]
    summary: str


class CannotRun(_Model):
    kind: Literal["cannot_run"] = "cannot_run"
    question: str


class Clean(_Model):
    """No new blocking finding; `findings` are the advisory ones (pre-existing or minor)."""

    kind: Literal["clean"] = "clean"
    findings: list[Finding] = []


class Blockers(_Model):
    kind: Literal["blockers"] = "blockers"
    findings: list[Finding]


class NoBlockers(_Model):
    """The review found nothing that blocks. `findings` are advisory; `result` is the work-item result."""

    kind: Literal["no_blockers"] = "no_blockers"
    findings: list[Finding]
    result: dict[str, JsonValue] | None = None


class Published(_Model):
    kind: Literal["published"] = "published"
    branch: str
    pr_number: int
    pr_url: str
    first: bool
    # the commit the branch is at now; CI results for any other commit are stale (README, "Stale CI results")
    head_sha: str | None = None


class StageError(_Model):
    """The runner raised or timed out. Written by the task, never by a stage."""

    kind: Literal["error"] = "error"
    detail: str


type StageOutcome = Annotated[
    PlanReady
    | NeedsInfo
    | Failed
    | TestWritten
    | NotReproduced
    | Reproduced
    | Deployed
    | NotDeployed
    | NotYet
    | Verified
    | NotVerified
    | ChangeReady
    | Passed
    | TestsFailed
    | CannotRun
    | Clean
    | Blockers
    | NoBlockers
    | Published
    | StageError,
    Field(discriminator="kind"),
]


class Answer(_Model):
    kind: Literal["answer"] = "answer"
    question_id: str
    text: str
    answered_by: str


class Cancel(_Model):
    kind: Literal["cancel"] = "cancel"
    by: str
    reason: str


class ChangesRequested(_Model):
    kind: Literal["changes_requested"] = "changes_requested"
    by: str
    comments: list[str]


class CiResult(_Model):
    kind: Literal["ci"] = "ci"
    state: Literal["green", "red"]
    detail: str = ""
    # the commit the result is for; once a publish recorded the head, a result for another commit is ignored
    head_sha: str | None = None


class PrMerged(_Model):
    kind: Literal["pr_merged"] = "pr_merged"
    by: str


class PrClosed(_Model):
    kind: Literal["pr_closed"] = "pr_closed"
    by: str


class NoAnswer(_Model):
    """Internal: the client did not answer a question in time (sent by the scheduled tick)."""

    kind: Literal["no_answer"] = "no_answer"


class CiTimeout(_Model):
    """Internal: no CI result arrived in time (sent by the scheduled tick)."""

    kind: Literal["ci_timeout"] = "ci_timeout"


class EnvironmentResolved(_Model):
    """A person confirmed the environment problem is fixed, so the item is closed."""

    kind: Literal["environment_resolved"] = "environment_resolved"
    by: str
    note: str = ""


type Signal = Annotated[
    Answer
    | Cancel
    | ChangesRequested
    | CiResult
    | PrMerged
    | PrClosed
    | NoAnswer
    | CiTimeout
    | EnvironmentResolved,
    Field(discriminator="kind"),
]

_OUTCOMES: TypeAdapter[StageOutcome] = TypeAdapter(StageOutcome)
_SIGNALS: TypeAdapter[Signal] = TypeAdapter(Signal)


def parse_outcome(data: object) -> StageOutcome:
    """Validate stored or received outcome data (a dict from JSON)."""
    return _OUTCOMES.validate_python(data)


def parse_signal(data: str) -> Signal:
    """Validate a signal sent as a JSON string (the form Celery carries)."""
    return _SIGNALS.validate_json(data)


def parse_input(data: object) -> StageOutcome | Signal:
    """Validate stored data that is either a stage outcome or a signal (both carry a distinct `kind`).

    Raises:
        pydantic.ValidationError: It is neither.
    """
    try:
        return _OUTCOMES.validate_python(data)
    except ValidationError:
        return _SIGNALS.validate_python(data)


def dump_signal(signal: Signal) -> str:
    """Serialize a signal to the JSON string that `parse_signal` and the Celery task take."""
    return signal.model_dump_json()
