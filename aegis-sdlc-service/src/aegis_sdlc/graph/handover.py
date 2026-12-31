"""Handover: the starting state of the graph for a work item the earlier pipeline (the v5 state machine) worked on.

A work item that was in flight when the graph took over has no checkpoint. Its graph starts from what already
happened, so the Supervisor continues from there instead of starting over with Pre QA:

- every finished stage run becomes an entry of the history (`{"stage", "outcome"}`), oldest first;
- the Coder's and Dev QA's runs in a row become one Dev team entry, so the rounds already spent count and the Dev
  Lead sees the change that is there;
- a last `{"handover": {...}}` entry says what the item was doing: its status, the agent it was queued for (if any),
  its round and pull request. The Supervisor's rule R0 continues with that agent; the Dev Lead's rule T0b continues
  with the team member;
- an open question is carried over, so a person's answer goes back to the agent that asked.

Runs of the retired QA stage have no agent in the graph and are left out.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_sdlc.core.domain import STAGE_FOR_STATUS, Stage, StageRunStatus, WorkItemStatus
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.dev_team.decision import CODER, DEV_QA
from aegis_sdlc.graph.agents import DEV_TEAM, GRAPH_STAGES, agent_for_stage
from aegis_sdlc.graph.state import Entry
from aegis_sdlc.models.tables import InboxSignal, StageRun, WorkItem
from aegis_sdlc.repositories import questions as questions_repo

# statuses a new work item has before its first agent ran: its graph starts fresh
_NEW = frozenset({WorkItemStatus.RECEIVED, WorkItemStatus.ACCEPTED, WorkItemStatus.PRE_QA})
_FINISHED = (StageRunStatus.SUCCEEDED.value, StageRunStatus.FAILED.value)
_ACTIVE = (StageRunStatus.DISPATCHED.value, StageRunStatus.RUNNING.value)


async def starting_state(session: AsyncSession, item: WorkItem) -> dict[str, Any] | None:
    """The graph's first state for an item the earlier pipeline worked on; None for a new item (a fresh start)."""
    runs = list(
        (
            await session.scalars(
                sa.select(StageRun).where(StageRun.work_item_id == item.id).order_by(StageRun.dispatched_at)
            )
        ).all()
    )
    finished = [
        r for r in runs if r.status in _FINISHED and r.result is not None and Stage(r.stage) in GRAPH_STAGES
    ]
    if not finished and WorkItemStatus(item.status) in _NEW:
        return None
    member = _queued_member(item, runs)
    results = history(finished, queued_member=member)
    question = await questions_repo.open_for_item(session, item.id)
    queued_for = DEV_TEAM if member in (CODER, DEV_QA) else member
    results.append(
        {
            "handover": {
                "from": "the earlier pipeline",
                "status": item.status,
                "queued_for": queued_for,
                "round": item.round,
                "pr_url": item.pr_url,
                "open_question": question.question if question is not None else None,
            }
        }
    )
    last = finished[-1].result if finished else None
    return {
        "work_item_id": str(item.id),
        "incident_id": item.incident_id,
        "results": results,
        "question": question.question if question is not None else None,
        "last_input": dict(last) if isinstance(last, dict) else None,
        # signals a graph of this item already took are in its history (or were applied by the earlier pipeline):
        # the new graph starts after them, so none is taken twice
        "inbox_after": await _taken_up_to(session, item),
    }


async def _taken_up_to(session: AsyncSession, item: WorkItem) -> int:
    """The newest inbox signal of the item that a graph already took (0 when none)."""
    newest = await session.scalar(
        sa.select(sa.func.max(InboxSignal.id)).where(
            InboxSignal.work_item_id == item.id, InboxSignal.taken_at.is_not(None)
        )
    )
    return int(newest or 0)


def history(finished: Sequence[StageRun], *, queued_member: str | None = None) -> list[Entry]:
    """The history entries of finished runs, oldest first, with the Coder's and Dev QA's runs as Dev team entries."""
    entries: list[Entry] = []
    team: list[Entry] = []

    def flush(in_progress: bool) -> None:
        if team:
            result = _team_result(team, in_progress=in_progress, queued_member=queued_member)
            # each run of the Coder and Dev QA in a row was one rework round of the earlier pipeline
            result["round"] = sum(1 for e in entries if "team" in e) + 1
            entries.append({"team": result})
            team.clear()

    for run in finished:
        agent = agent_for_stage(Stage(run.stage))
        entry: Entry = {"stage": agent, "outcome": dict(run.result or {})}
        if agent in (CODER, DEV_QA):
            team.append(entry)
            continue
        flush(in_progress=False)
        entries.append(entry)
    # a team run the item is still in (its next run is the Coder's or Dev QA's) is handed over as it is
    flush(in_progress=queued_member in (CODER, DEV_QA))
    return entries


def _team_result(team: Sequence[Entry], *, in_progress: bool, queued_member: str | None) -> Entry:
    """What a run of the Coder and Dev QA came to, in the form the Dev team reports it."""
    last = team[-1]
    outcome = last.get("outcome")
    kind = outcome.get("kind") if isinstance(outcome, dict) else None
    coder_runs = sum(1 for e in team if e.get("stage") == CODER)
    result: dict[str, JsonValue] = {
        "reason": "work of the earlier pipeline",
        "coder_runs": coder_runs,
        "last_outcome": outcome if isinstance(outcome, dict) else None,
        "handed_over": True,
    }
    if in_progress:
        return {**result, "action": "handed_over", "queued_for": queued_member}
    if last.get("stage") == DEV_QA and kind == "passed":
        return {**result, "action": "ready_for_review"}
    if kind in ("needs_info", "cannot_run") and isinstance(outcome, dict):
        return {**result, "action": "needs_info", "question": outcome.get("question")}
    if kind in ("failed", "error"):
        return {**result, "action": "failed"}
    return {**result, "action": "handed_over", "queued_for": None}


def _queued_member(item: WorkItem, runs: Sequence[StageRun]) -> str | None:
    """The agent the item was queued for: its admitted run's, or the one its next status names."""
    current = next((r for r in runs if r.id == item.current_stage_run_id), None)
    stage: Stage | None = None
    if current is not None and current.status in _ACTIVE:
        stage = Stage(current.stage)
    elif item.next_status is not None:
        stage = STAGE_FOR_STATUS.get(WorkItemStatus(item.next_status))
    if stage is None or stage not in GRAPH_STAGES:
        return None
    return agent_for_stage(stage)
