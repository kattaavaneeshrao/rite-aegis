"""What the Dev Lead may decide, and the checks the code makes on a decision."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from aegis_sdlc.core.json_types import JsonValue

CODER = "coder"
DEV_QA = "dev_qa"

LeadAction = Literal["run_coder", "run_dev_qa", "ready_for_review", "needs_replan", "needs_info", "failed"]
# the decisions that end the team's run and go back to the Supervisor
TEAM_RESULTS = frozenset({"ready_for_review", "needs_replan", "needs_info", "failed"})


class LeadDecision(BaseModel):
    """One Dev Lead decision. `guidance` goes to the Coder, `question` with `needs_info`."""

    model_config = ConfigDict(extra="forbid")

    action: LeadAction
    reason: str = Field(min_length=1, max_length=2000)
    rule_applied: str | None = Field(default=None, max_length=200)
    guidance: str | None = Field(default=None, max_length=4000)
    question: str | None = Field(default=None, max_length=2000)


def dev_qa_passed_last(team_results: Sequence[Mapping[str, JsonValue]]) -> bool:
    """True when the team's newest Dev QA result passed and no Coder run came after it."""
    for entry in reversed(team_results):
        outcome = entry.get("outcome")
        kind = outcome.get("kind") if isinstance(outcome, dict) else None
        if entry.get("stage") == CODER:
            return False
        if entry.get("stage") == DEV_QA:
            return kind == "passed"
    return False


def problems(
    decision: LeadDecision, team_results: Sequence[Mapping[str, JsonValue]], *, change_exists: bool = False
) -> list[str]:
    """What is wrong with a decision (empty when it can be carried out).

    `change_exists` is true when an earlier team run of the work item already made a change (Dev QA can test it).
    A change is ready for review only once Dev QA passed the latest change (FR-DEV-04): that is a rule of the
    business, not a route, so the code holds it. Dev QA needs a change to test.
    """
    found: list[str] = []
    if decision.action == "needs_info" and not (decision.question or "").strip():
        found.append("`needs_info` needs a `question`")
    if decision.action == "ready_for_review" and not dev_qa_passed_last(team_results):
        found.append("a change is ready for review only once Dev QA passed the latest change")
    if (
        decision.action == "run_dev_qa"
        and not change_exists
        and not any(e.get("stage") == CODER for e in team_results)
    ):
        found.append("Dev QA needs a change: run the Coder first")
    return found


def decision_schema() -> dict[str, JsonValue]:
    """The JSON Schema the gateway holds the model's reply to."""
    schema: dict[str, JsonValue] = LeadDecision.model_json_schema()
    return schema
