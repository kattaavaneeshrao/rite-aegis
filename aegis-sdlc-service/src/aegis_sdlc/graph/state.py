"""The state of a work item's graph (shared by the Supervisor and every agent) and of the Dev team (Lead, Coder, Dev QA).

Only JSON values: a checkpoint is readable and never holds code or secrets (agents' results are already redacted).
Lists only grow (append reducers), so a step that runs again after a restart adds to the history, never rewrites it.
"""

from __future__ import annotations

import operator
from typing import Annotated, TypedDict

from aegis_sdlc.core.json_types import JsonValue

type Entry = dict[str, JsonValue]


class SdlcState(TypedDict, total=False):
    """The work item's global state."""

    work_item_id: str
    incident_id: str
    # what happened, oldest first: `{"stage": ..., "outcome": {...}}` (an agent), `{"team": {...}}` (the Dev team),
    # `{"signal": {...}}` (from outside: CI, a merge, change requests, a person's answer, a timeout), and for an item
    # the earlier pipeline started, `{"handover": {...}}` after its history (`graph.handover`)
    results: Annotated[list[Entry], operator.add]
    # the Supervisor's decisions (`Decided.record()`) and the hard limits' decisions, oldest first
    decisions: Annotated[list[Entry], operator.add]
    # model tokens used, one entry per decision or agent run
    usage: Annotated[list[int], operator.add]
    # the newest agent outcome or signal, as JSON: what a decision is written on the work item against
    last_input: Entry | None
    # every agent outcome and signal since the last write on the work item, oldest first: a write records the facts of
    # each (a pull request opened, a merge, a deployment), not only the newest one's
    unwritten: list[Entry]
    # what the Supervisor told the next agent; cleared once that agent ran
    guidance: str | None
    # the question put to a person, and the person's answer once it arrives
    question: str | None
    answer: str | None
    # the agent the graph waits to run (its stage run is queued for admission)
    pending: str | None
    # the round the Dev team's next run works in, and the Coder runs already in it (it goes on after a question)
    team_round: int
    team_coder_runs_before: int
    # the inbox signals up to this id are in `results`
    inbox_after: int


class TeamState(TypedDict, total=False):
    """The Dev team's state: only its `result` goes back to the work item's state."""

    work_item_id: str
    incident_id: str
    guidance: str | None
    plan: Entry
    # the rework round this team run works in, the Coder runs already in it, whether a change exists at all (an
    # earlier round made one), and the model tokens left
    round: int
    coder_runs_before: int
    change_exists: bool
    # the previous team run's result, if any
    previous: Entry | None
    tokens_left: int
    # `{"stage": "coder" | "dev_qa", "outcome": {...}}`, oldest first
    team_results: Annotated[list[Entry], operator.add]
    lead_decisions: Annotated[list[Entry], operator.add]
    usage: Annotated[list[int], operator.add]
    # what the Lead told the Coder for its next run
    coder_guidance: str | None
    pending: str | None
    # the team's result: `{"action", "reason", "question", "coder_runs", "last_outcome", "limit"}`
    result: Entry | None
