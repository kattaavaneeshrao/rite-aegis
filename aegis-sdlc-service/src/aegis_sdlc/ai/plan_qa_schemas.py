"""The `finish` objects of the Planner and QA agents. The JSON schemas go to the gateway; the models validate replies."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from aegis_sdlc.core.json_types import JsonValue

Short = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=600)]
Long = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
Path = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=400)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PlanStep(_Model):
    """One concrete step of the change."""

    file: Path
    what: Long


class AffectedFile(_Model):
    """A file the Coder may edit (or create) for this item."""

    path: Path
    change: Literal["modify", "create"] = "modify"
    why: Short


class PlannerFinish(_Model):
    """What the Planner ends with."""

    outcome: Literal["plan_ready", "needs_info", "failed"]
    classification: Literal["defect", "missing_guard", "config_or_dependency", "not_a_code_change"] | None = (
        None
    )
    root_cause: Long | None = None
    acceptance_criteria: Annotated[list[Short], Field(max_length=10)] = Field(default_factory=list)
    # checks the Planner adds on top of the acceptance criteria; they never replace one
    technical_checks: Annotated[list[Short], Field(max_length=10)] = Field(default_factory=list)
    steps: Annotated[list[PlanStep], Field(max_length=20)] = Field(default_factory=list)
    affected_files: Annotated[list[AffectedFile], Field(max_length=20)] = Field(default_factory=list)
    must_not_change: Annotated[list[Short], Field(max_length=10)] = Field(default_factory=list)
    risks: Annotated[list[Short], Field(max_length=10)] = Field(default_factory=list)
    # why the Planner failed; whether the problem reproduces is Pre QA's decision, so the Planner has no field for it
    reason: Long | None = None
    test_hint: Long | None = None
    question: Long | None = None
    notes: Long | None = None

    @model_validator(mode="after")
    def _complete(self) -> PlannerFinish:
        if self.outcome == "plan_ready":
            missing = [
                name
                for name, ok in (
                    ("root_cause", bool(self.root_cause)),
                    ("acceptance_criteria", bool(self.acceptance_criteria)),
                    ("steps", bool(self.steps)),
                    ("affected_files", bool(self.affected_files)),
                )
                if not ok
            ]
            if missing:
                raise ValueError(f"plan_ready needs: {', '.join(missing)}")
            if len({f.path for f in self.affected_files}) != len(self.affected_files):
                raise ValueError("affected_files lists a path twice")
        if self.outcome == "needs_info" and not self.question:
            raise ValueError("needs_info needs a question")
        if self.outcome == "failed" and not self.reason:
            raise ValueError("failed needs a reason")
        return self


class AcceptanceCheck(_Model):
    """One observable check the fix must satisfy."""

    description: Short
    verified_by: Short


class QaFinish(_Model):
    """What QA ends with."""

    outcome: Literal["test_written", "not_reproduced", "needs_info", "failed"]
    test_files: Annotated[list[Path], Field(max_length=5)] = Field(default_factory=list)
    test_names: Annotated[list[Short], Field(max_length=10)] = Field(default_factory=list)
    expected_symptom: Short | None = None
    acceptance_checks: Annotated[list[AcceptanceCheck], Field(max_length=10)] = Field(default_factory=list)
    rationale: Long | None = None
    reason: Long | None = None
    question: Long | None = None
    notes: Long | None = None

    @model_validator(mode="after")
    def _complete(self) -> QaFinish:
        if self.outcome == "test_written":
            if not self.test_files or not self.expected_symptom or not self.acceptance_checks:
                raise ValueError("test_written needs test_files, expected_symptom and acceptance_checks")
        elif self.outcome == "not_reproduced" and not self.reason:
            raise ValueError("not_reproduced needs a reason")
        elif self.outcome == "needs_info" and not self.question:
            raise ValueError("needs_info needs a question")
        elif self.outcome == "failed" and not self.reason:
            raise ValueError("failed needs a reason")
        return self


def planner_schema() -> dict[str, JsonValue]:
    """JSON schema of `PlannerFinish`."""
    return PlannerFinish.model_json_schema()


def qa_schema() -> dict[str, JsonValue]:
    """JSON schema of `QaFinish`."""
    return QaFinish.model_json_schema()
