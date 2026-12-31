"""Handover: a work item the earlier pipeline (the v5 state machine) worked on, with no graph yet, continues where it
stood instead of starting over with Pre QA. The deciders follow the default rules (R0, T0b)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa

from aegis_sdlc.core.domain import Stage, StageRunStatus, WorkItemStatus
from aegis_sdlc.graph import handover
from aegis_sdlc.graph.runner import resume_graph, run_graph_for_stage
from aegis_sdlc.models.tables import StageRun, WorkItem
from aegis_sdlc.pipeline.outcomes import (
    ChangeReady,
    Clean,
    NoBlockers,
    Passed,
    PlanReady,
    PrMerged,
    Published,
    Reproduced,
    StageOutcome,
    TestsFailed,
)
from tests.agent_helpers import ScriptedLLM
from tests.fakes.harness import Harness
from tests.fakes.supervisor import V5Lead, V5Supervisor

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("verified_step_log")]

T0 = datetime(2026, 11, 1, 9, 0, tzinfo=UTC)
CODE = Reproduced(cause="code", evidence="500 on /total", summary="the total fails")
PLAN = PlanReady(plan="keep the last item", reproducible=True)
CHANGE = ChangeReady(summary="keep the last item", files=["shop/total.py"])
PUBLISHED = Published(branch="sdlc/inc", pr_number=7, pr_url="https://x/pull/7", first=True)


async def _earlier_pipeline(
    harness: Harness,
    done: list[tuple[Stage, StageOutcome]],
    *,
    status: WorkItemStatus,
    queued: Stage | None,
    round_: int = 1,
) -> tuple[uuid.UUID, uuid.UUID | None]:
    """An item as the v5 pipeline left it: finished runs, its status, and a dispatched run if it was queued."""
    item_id = await harness.accept()
    async with harness.factory() as session, session.begin():
        await session.execute(sa.delete(StageRun).where(StageRun.work_item_id == item_id))
        last: StageRun | None = None
        for i, (stage, outcome) in enumerate(done):
            last = StageRun(
                work_item_id=item_id,
                stage=stage.value,
                round=round_,
                status=StageRunStatus.SUCCEEDED.value,
                dispatched_at=T0 + timedelta(minutes=i),
                finished_at=T0 + timedelta(minutes=i, seconds=30),
                result=outcome.model_dump(mode="json"),
            )
            session.add(last)
        current = last
        if queued is not None:
            current = StageRun(
                work_item_id=item_id,
                stage=queued.value,
                round=round_,
                status=StageRunStatus.DISPATCHED.value,
                dispatched_at=T0 + timedelta(hours=1),
            )
            session.add(current)
        await session.flush()
        item = await session.get(WorkItem, item_id)
        assert item is not None
        item.status = status.value
        item.next_status = None
        item.round = round_
        item.current_stage_run_id = current.id if current is not None else None
        if status is WorkItemStatus.PR_OPEN:
            item.pr_url, item.pr_number, item.branch_name = (
                PUBLISHED.pr_url,
                PUBLISHED.pr_number,
                PUBLISHED.branch,
            )
        run_id = current.id if queued is not None and current is not None else None
    return item_id, run_id


async def test_an_item_in_testing_continues_with_dev_qa_not_a_new_coder_run(harness: Harness) -> None:
    item_id, run_id = await _earlier_pipeline(
        harness,
        [(Stage.PRE_QA, CODE), (Stage.PLANNER, PLAN), (Stage.CODER, CHANGE)],
        status=WorkItemStatus.TESTING,
        queued=Stage.TESTER,
    )
    assert run_id is not None
    async with harness.factory() as session:
        item = await session.get(WorkItem, item_id)
        assert item is not None
        state = await handover.starting_state(session, item)
    assert state is not None
    entries = state["results"]
    assert [e.get("stage") for e in entries[:2]] == ["pre_qa", "planner"]
    assert entries[2]["team"]["action"] == "handed_over"
    assert (entries[2]["team"]["queued_for"], entries[2]["team"]["coder_runs"]) == ("dev_qa", 1)
    assert entries[-1]["handover"]["queued_for"] == "dev_team"

    await run_graph_for_stage(
        harness.factory,
        stage_run_id=run_id,
        registry=harness.stages.registry(),
        llm=ScriptedLLM([]),
        settings=harness.settings,
        dispatcher=harness.dispatcher,
        supervisor=V5Supervisor(),
        lead=V5Lead(),
    )

    # Dev QA ran in the queued run; the Coder did not run again; the item goes on to the scan
    assert harness.stages.runs_of(Stage.CODER) == []
    assert len(harness.stages.runs_of(Stage.TESTER)) == 1
    item = await harness.item(item_id)
    assert item.next_status == WorkItemStatus.SCANNING
    decisions = await harness.decisions(item_id)
    assert "supervisor: run dev_team" in decisions
    assert "dev lead: run dev_qa" in decisions


async def test_an_item_waiting_on_its_pull_request_takes_the_merge(harness: Harness) -> None:
    item_id, _ = await _earlier_pipeline(
        harness,
        [
            (Stage.PRE_QA, CODE),
            (Stage.PLANNER, PLAN),
            (Stage.CODER, CHANGE),
            (Stage.TESTER, TestsFailed(new_failures=["t"], summary="1 failed")),
            (Stage.CODER, CHANGE),
            (Stage.TESTER, Passed(summary="green")),
            (Stage.SCANNER, Clean()),
            (Stage.REVIEWER, NoBlockers(findings=[])),
            (Stage.PUBLISHER, PUBLISHED),
        ],
        status=WorkItemStatus.PR_OPEN,
        queued=None,
        round_=2,
    )

    await harness.apply(item_id, PrMerged(by="alice"))
    harness.dispatcher.queue.clear()
    assert await resume_graph(
        harness.factory,
        work_item_id=item_id,
        llm=ScriptedLLM([]),
        settings=harness.settings,
        dispatcher=harness.dispatcher,
        supervisor=V5Supervisor(),
        lead=V5Lead(),
    )

    item = await harness.item(item_id)
    assert item.next_status == WorkItemStatus.DEPLOYING
    assert "supervisor: merged: deployment check next" in await harness.decisions(item_id)
    # the two Coder runs of the earlier pipeline count as rounds
    async with harness.factory() as session:
        item_row = await session.get(WorkItem, item_id)
        assert item_row is not None
        state = await handover.starting_state(session, item_row)
    assert state is not None
    assert [e["team"]["coder_runs"] for e in state["results"] if "team" in e] == [2]
