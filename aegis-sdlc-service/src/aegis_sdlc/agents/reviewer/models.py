"""Schemas of the review stage: what the reviewer model may say, and the final result sent to Aegis.

The reviewer's reply is untrusted text that happens to be JSON: `gate` re-checks every claim in it
before it becomes a `Finding`, and the decision it reports is recomputed by the worker.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.pipeline.outcomes import Finding

REVIEWER_AGENT = "sdlc_reviewer"
CODER_AGENT = "sdlc_coder"

type ReviewSeverity = Literal["CRITICAL", "HIGH", "MEDIUM", "LOW"]
type CriterionStatus = Literal["VERIFIED", "PARTIAL", "MISSING"]
type Decision = Literal["approve", "request_changes", "comment"]


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ReviewFinding(_Model):
    """One problem the reviewer claims, with the proof the gate asks for."""

    severity: ReviewSeverity
    confidence: int = Field(ge=0, le=100)
    path: str = Field(max_length=400)
    line: int = Field(ge=1)
    message: str = Field(min_length=1, max_length=1000)
    failure_scenario: str = Field(default="", max_length=1000)
    evidence: str = Field(default="", max_length=1000)


class CriterionCheck(_Model):
    """The verdict on one acceptance criterion."""

    criterion: str = Field(min_length=1, max_length=500)
    status: CriterionStatus
    evidence: str = Field(default="", max_length=1000)


class FinishAction(BaseModel):
    """The review: the arguments of the loop's `finish`. `findings` may be empty: a clean change is a valid answer.

    Unknown keys are ignored, not refused: whatever the model adds, the gate only reads the fields below.
    """

    model_config = ConfigDict(frozen=True, extra="ignore")

    decision: Decision
    summary: str = Field(max_length=2000)
    findings: list[ReviewFinding] = Field(default_factory=list, max_length=40)
    # Required, at least one: there is always the acceptance check itself. Seen live: a forced last turn finished with
    # no criteria at all ("all criteria are verified" only in the summary), which the gate rightly counts as unproven;
    # required here, structured output makes the model list them.
    criteria: list[CriterionCheck] = Field(min_length=1, max_length=20)


class ReviewVerdict(_Model):
    """What the review concluded after the gate."""

    decision: Decision
    model_decision: Decision
    summary: str
    model: str
    prompt_version: str
    blockers: list[Finding]
    advisories: list[Finding]
    criteria: list[CriterionCheck]
    dropped: int = 0
    demoted: int = 0


class ChangedFile(_Model):
    path: str
    added: int
    removed: int


class WorkItemResult(_Model):
    """The result the service reports to Aegis for one work item (carried in `summary.result`)."""

    schema_version: Literal[1] = 1
    work_item_id: str
    round: int
    repository: str
    base_branch: str
    branch_name: str | None
    diff: str
    diff_truncated: bool
    files: list[ChangedFile]
    tests: dict[str, JsonValue]
    findings: list[Finding]
    not_reproduced: bool
    not_reproduced_reason: str | None
    review: dict[str, JsonValue]
    step_log: dict[str, JsonValue]

    def as_json(self) -> dict[str, JsonValue]:
        """The result as the JSON object stored in the item's summary."""
        return self.model_dump(mode="json")
