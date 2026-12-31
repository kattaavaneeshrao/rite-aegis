"""What the Supervisor may decide, and the structural checks the code makes on a decision (never on the route)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from aegis_sdlc.core.json_types import JsonValue

PRE_QA = "pre_qa"
PLANNER = "planner"
DEV_TEAM = "dev_team"
SECURITY_SCAN = "security_scan"
REVIEWER = "reviewer"
PR_AGENT = "pr_agent"
DEPLOY_CHECKER = "deploy_checker"
POST_QA = "post_qa"
# what the Supervisor can run: every agent, and the Dev team (the Dev Lead with the Coder and Dev QA)
AVAILABLE_TARGETS: tuple[str, ...] = (
    PRE_QA,
    PLANNER,
    DEV_TEAM,
    SECURITY_SCAN,
    REVIEWER,
    PR_AGENT,
    DEPLOY_CHECKER,
    POST_QA,
)

Action = Literal["run", "ask_person", "wait", "finish"]
EndReason = Literal["resolved", "not_reproducible", "environment_issue", "closed", "failed"]
WaitFor = Literal["answer", "ci", "merge", "change_request", "pr_closed"]
# the longest a run may be put off (a deployment re-check, for example)
MAX_DELAY_SECONDS = 24 * 3600


class SupervisorDecision(BaseModel):
    """One decision. `target` (and `delay_seconds`) go with `run`, `question` with `ask_person`, `waiting_for`
    with `wait`, `end_reason` with `finish`."""

    model_config = ConfigDict(extra="forbid")

    action: Action
    target: str | None = Field(default=None, max_length=40)
    delay_seconds: int | None = Field(default=None, ge=0, le=MAX_DELAY_SECONDS)
    waiting_for: list[WaitFor] | None = None
    reason: str = Field(min_length=1, max_length=2000)
    rule_applied: str | None = Field(default=None, max_length=200)
    guidance: str | None = Field(default=None, max_length=4000)
    question: str | None = Field(default=None, max_length=2000)
    end_reason: EndReason | None = None
    # with `finish`: one sentence worth remembering for later work on this repository or incident (kept by the service)
    lesson: str | None = Field(default=None, max_length=300)


def problems(decision: SupervisorDecision, available: Sequence[str]) -> list[str]:
    """What is structurally wrong with a decision (empty when it can be carried out).

    Only structure is checked: that a target exists, that a question has text, that a finish says how. Which step
    comes next is the Supervisor's choice and is never checked here.
    """
    found: list[str] = []
    if decision.action == "run":
        if not decision.target:
            found.append("`run` needs a `target`")
        elif decision.target not in available:
            found.append(
                f"`{decision.target}` is not an available agent; choose one of: {', '.join(available)}"
            )
    elif decision.delay_seconds:
        found.append("`delay_seconds` only goes with `run`")
    if decision.action == "ask_person" and not (decision.question or "").strip():
        found.append("`ask_person` needs a `question`")
    if decision.action == "finish" and decision.end_reason is None:
        found.append("`finish` needs an `end_reason`")
    return found


def decision_schema() -> dict[str, JsonValue]:
    """The JSON Schema the gateway holds the model's reply to."""
    schema: dict[str, JsonValue] = SupervisorDecision.model_json_schema()
    return schema
