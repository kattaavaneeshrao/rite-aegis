"""The port every stage implements, and what a stage is told about the work item."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Protocol

from aegis_sdlc.core.domain import Stage
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.pipeline.outcomes import StageOutcome


@dataclass(frozen=True)
class WorkItemSnapshot:
    """The parts of a work item a stage may read (a copy, so a runner cannot write to the row)."""

    id: uuid.UUID
    client_id: str
    incident_id: str
    diagnosis_id: str
    plan_id: str
    repo_full_name: str
    base_branch: str
    acceptance_check: str
    reproducible: bool | None
    branch_name: str | None
    pr_number: int | None
    pr_url: str | None
    approval_id: str = ""
    # the commit of the last publish (a later round's push goes on top of it)
    head_sha: str | None = None


@dataclass(frozen=True)
class PreviousOutcome:
    """A finished stage run of this item."""

    stage: Stage
    round: int
    outcome: StageOutcome


@dataclass(frozen=True)
class QuestionSnapshot:
    """The latest question asked for this item; `answer` is None while it is open."""

    id: uuid.UUID
    stage: Stage
    question: str
    answer: str | None
    answered_by: str | None


@dataclass(frozen=True)
class StageContext:
    """Everything a runner gets for one stage run."""

    stage: Stage
    stage_run_id: uuid.UUID
    attempt: int
    round: int
    work_item: WorkItemSnapshot
    previous_outcomes: tuple[PreviousOutcome, ...] = ()
    question: QuestionSnapshot | None = None
    # the `rework` event data (round, cause, details) that sent the item back to coding this round
    rework: dict[str, JsonValue] | None = None
    # what the Supervisor told this agent to look at or do differently (model text: sent to the agent as data)
    guidance: str | None = None


class StageRunner(Protocol):
    """Does the work of one stage. Raising (or timing out) becomes an `error` outcome."""

    stage: Stage

    async def run(self, ctx: StageContext) -> StageOutcome:
        """Run the stage and report what happened."""
        ...
