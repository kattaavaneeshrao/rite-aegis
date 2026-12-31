"""The whole lifecycle on fake stages: real database, real transactions, an inline dispatcher."""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import Awaitable

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.core.domain import Stage, StageRunStatus, WorkItemStatus
from aegis_sdlc.graph import runner as graph_runner
from aegis_sdlc.models.tables import Question
from aegis_sdlc.pipeline.outcomes import (
    Answer,
    Blockers,
    Cancel,
    ChangesRequested,
    CiResult,
    Clean,
    Failed,
    Finding,
    NeedsInfo,
    NotReproduced,
    PrClosed,
    PrMerged,
    TestsFailed,
)
from aegis_sdlc.pipeline.service import on_stage_result
from aegis_sdlc.pipeline.stage_run import execute_stage_run
from tests.fakes.harness import Harness
from tests.fakes.stages import PR_URL, ScriptedStages

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("verified_step_log")]

BLOCKER = Finding(source="semgrep", severity="blocker", message="sql injection")
FAILING = TestsFailed(new_failures=["tests/test_total.py::test_last"], summary="1 failed")


async def _types(harness: Harness, item_id: uuid.UUID) -> list[str]:
    return [event_type for event_type, _ in await harness.events(item_id)]


async def test_reproducible_item_goes_from_accepted_to_resolved(harness: Harness) -> None:
    item_id = await harness.accept()
    await harness.drain()

    item = await harness.item(item_id)
    assert item.status == WorkItemStatus.PR_OPEN
    assert (item.next_status, item.round, item.reproducible) == (None, 1, True)
    assert (item.branch_name, item.pr_number, item.pr_url) == ("sdlc/inc-1", 7, PR_URL)

    await harness.signal(item_id, CiResult(state="green"))
    assert (await harness.item(item_id)).status == WorkItemStatus.DONE
    await harness.signal(item_id, PrMerged(by="alice"))

    # the merge is followed by the deployment check and Post QA, which the fakes answer
    assert (await harness.item(item_id)).status == WorkItemStatus.RESOLVED
    events = await harness.events(item_id)
    assert [event_type for event_type, _ in events] == [
        "accepted",
        "pr_opened",
        "done",
        "merged",
        "deployed",
        "resolved",
    ]
    summary = {
        "pre_qa": {
            "evidence": "the checkout total drops the last item",
            "steps": ["ran the checkout with two items"],
            "summary": "the last item goes missing",
            "error_signature": "",
            "acceptance_criteria": [],
        },
        "plan": "fix the total",
        "change_summary": "keep the last item",
        "files": ["shop/total.py"],
        "scan_notes": [],
    }
    assert events[1][1] == {"pr_url": PR_URL, "pr_number": 7, "branch": "sdlc/inc-1"}
    assert events[2][1] == {"pr_url": PR_URL, "summary": summary}
    assert events[3][1] == {"pr_url": PR_URL, "merged_by": "alice", "summary": summary}
    assert events[4][1] == {"head_sha": "0123456789abcdef", "evidence": "CI is green on the merge commit"}
    resolved = events[5][1]
    assert isinstance(resolved, dict)
    deployed_at = resolved["deployed_at"]
    assert isinstance(deployed_at, str) and deployed_at
    assert resolved == {
        "evidence": "the checkout total keeps the last item",
        "summary": {**summary, "deployed": {"head_sha": "0123456789abcdef", "deployed_at": deployed_at}},
        "error_signature": "",
        "merge_sha": "0123456789abcdef",
        "deployed_at": deployed_at,
        "pr_url": PR_URL,
    }


async def test_every_transition_is_in_the_step_log(harness: Harness) -> None:
    item_id = await harness.accept()
    await harness.drain()
    await harness.signal(item_id, CiResult(state="green"))
    await harness.signal(item_id, PrMerged(by="alice"))

    # the v5 order, decided by the Supervisor and the Dev Lead (each decision once, named by its decider); signals
    # from outside are kept for the Supervisor, which decides on them
    assert await harness.decisions(item_id) == [
        "received",
        "accepted",
        "admit PRE_QA",
        "supervisor: run pre_qa",
        "supervisor: queue PLANNING",
        "admit PLANNING",
        "supervisor: queue CODING",
        "admit CODING",
        "dev lead: run coder",
        "dev lead: queue TESTING",
        "admit TESTING",
        "dev lead: ready for review",
        "supervisor: queue SCANNING",
        "admit SCANNING",
        "supervisor: queue REVIEWING",
        "admit REVIEWING",
        "supervisor: queue PR_OPEN",
        "admit PR_OPEN",
        "supervisor: published",
        "kept for the Supervisor",
        "supervisor: done",
        "kept for the Supervisor",
        "supervisor: merged: deployment check next",
        "admit DEPLOYING",
        "supervisor: deployed: post QA next",
        "admit POST_QA",
        "supervisor: resolved",
    ]


async def test_stages_get_the_context_of_the_run(harness: Harness, stages: ScriptedStages) -> None:
    await harness.accept()
    await harness.drain()

    assert [ctx.stage for ctx in stages.contexts] == [
        Stage.PRE_QA,
        Stage.PLANNER,
        Stage.CODER,
        Stage.TESTER,
        Stage.SCANNER,
        Stage.REVIEWER,
        Stage.PUBLISHER,
    ]
    coder = stages.runs_of(Stage.CODER)[0]
    assert (coder.round, coder.attempt, coder.work_item.repo_full_name) == (1, 1, "acme/shop")
    assert [p.stage for p in coder.previous_outcomes] == [Stage.PRE_QA, Stage.PLANNER]
    assert stages.runs_of(Stage.PUBLISHER)[0].previous_outcomes[-1].stage == Stage.REVIEWER


async def test_a_problem_that_does_not_reproduce_ends_the_item(
    harness: Harness, stages: ScriptedStages
) -> None:
    stages.script = {(Stage.PRE_QA, 0): NotReproduced(reason="passes on main")}
    item_id = await harness.accept()
    await harness.drain()

    item = await harness.item(item_id)
    assert (item.status, item.reproducible, item.not_reproducible_reason) == (
        WorkItemStatus.NOT_REPRODUCIBLE,
        False,
        "passes on main",
    )
    assert not stages.runs_of(Stage.PLANNER)
    assert await _types(harness, item_id) == ["accepted", "not_reproducible"]
    assert (await harness.events(item_id))[1][1] == {"reason": "passes on main"}


async def test_a_failed_dev_qa_run_goes_back_to_the_coder_in_the_same_round(
    harness: Harness, stages: ScriptedStages
) -> None:
    stages.script = {(Stage.TESTER, 1): [FAILING]}
    item_id = await harness.accept()
    await harness.drain()

    # the Dev Lead's loop of the Coder and Dev QA is one rework round: no `rework`, the round stays 1
    item = await harness.item(item_id)
    assert (item.status, item.round) == (WorkItemStatus.PR_OPEN, 1)
    assert await _types(harness, item_id) == ["accepted", "pr_opened"]
    first, second = stages.runs_of(Stage.CODER)
    assert (first.round, second.round) == (1, 1)
    # the Coder is told what failed
    assert second.guidance is not None and "1 failed" in second.guidance


async def test_a_round_allows_three_coder_runs(harness: Harness, stages: ScriptedStages) -> None:
    stages.script = {(Stage.TESTER, 1): FAILING}
    item_id = await harness.accept()
    await harness.drain()

    # the fourth Coder run of round 1 is refused; the team reports failure, and the work item ends
    item = await harness.item(item_id)
    assert (item.status, item.round, item.reason) == (WorkItemStatus.FAILED, 1, "stage_failed")
    assert len(stages.runs_of(Stage.CODER)) == 3


@pytest.mark.parametrize(
    ("stage", "outcome", "cause"),
    [
        (Stage.SCANNER, Blockers(findings=[BLOCKER]), "scanner_blockers"),
        (Stage.REVIEWER, Blockers(findings=[BLOCKER]), "review_blockers"),
    ],
)
async def test_rework_from_a_stage(
    harness: Harness, stages: ScriptedStages, stage: Stage, outcome: Blockers | TestsFailed, cause: str
) -> None:
    stages.script = {(stage, 1): outcome}
    item_id = await harness.accept()
    await harness.drain()

    item = await harness.item(item_id)
    assert (item.status, item.round) == (WorkItemStatus.PR_OPEN, 2)
    events = await harness.events(item_id)
    assert [event_type for event_type, _ in events] == ["accepted", "rework", "pr_opened"]
    rework = events[1][1]
    assert (rework["round"], rework["cause"]) == (2, cause)
    # the coder of round 2 is told why it is back
    second_coder = stages.runs_of(Stage.CODER)[1]
    assert second_coder.round == 2
    assert second_coder.rework == rework


async def test_rework_from_red_ci_and_requested_changes(harness: Harness, stages: ScriptedStages) -> None:
    item_id = await harness.accept()
    await harness.drain()

    await harness.signal(item_id, CiResult(state="red", detail="lint failed"))
    assert (await harness.item(item_id)).round == 2
    await harness.signal(item_id, CiResult(state="green"))
    await harness.signal(item_id, ChangesRequested(by="alice", comments=["rename x"]))

    item = await harness.item(item_id)
    assert (item.status, item.round) == (WorkItemStatus.PR_OPEN, 3)
    events = await harness.events(item_id)
    # republishing updates the same pull request, so `pr_opened` is not repeated
    assert [event_type for event_type, _ in events] == ["accepted", "pr_opened", "rework", "done", "rework"]
    assert events[2][1] == {"round": 2, "cause": "ci_red", "details": {"detail": "lint failed"}}
    assert events[4][1] == {
        "round": 3,
        "cause": "changes_requested",
        "details": {"comments": ["rename x"], "by": "alice"},
    }
    assert stages.runs_of(Stage.PUBLISHER)[1].work_item.pr_number == 7


async def test_the_fourth_round_ends_the_item(harness: Harness, stages: ScriptedStages) -> None:
    # the review finds blockers in every round: each sends the Dev team back for a new round
    stages.script = {(Stage.REVIEWER, n): Blockers(findings=[BLOCKER]) for n in (1, 2, 3)}
    item_id = await harness.accept()
    await harness.drain()

    item = await harness.item(item_id)
    assert (item.status, item.round, item.reason) == (WorkItemStatus.FAILED, 3, "rounds_exhausted")
    events = await harness.events(item_id)
    assert [event_type for event_type, _ in events] == ["accepted", "rework", "rework", "failed"]
    assert [data["round"] for event_type, data in events if event_type == "rework"] == [2, 3]
    assert events[3][1]["reason"] == "rounds_exhausted"
    assert len(stages.runs_of(Stage.CODER)) == 3


async def test_a_question_pauses_the_item_and_the_answer_resumes_the_same_round(
    harness: Harness, stages: ScriptedStages, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    stages.script = {(Stage.PLANNER, 0): [NeedsInfo(question="which currency?")]}
    item_id = await harness.accept()
    await harness.drain()

    item = await harness.item(item_id)
    assert item.status == WorkItemStatus.NEEDS_INFO
    async with session_factory() as session:
        question = await session.scalar(sa.select(Question).where(Question.work_item_id == item_id))
    assert question is not None
    assert (question.stage, question.resume_status, question.round) == ("planner", "PLANNING", 0)
    events = await harness.events(item_id)
    assert events[1] == (
        "needs_info",
        {
            "question_id": str(question.id),
            "question": "which currency?",
            "stage": "planner",
            "reminder": False,
        },
    )

    await harness.signal(item_id, Answer(question_id=str(question.id), text="EUR", answered_by="alice"))

    assert (await harness.item(item_id)).status == WorkItemStatus.PR_OPEN
    planner_runs = stages.runs_of(Stage.PLANNER)
    assert [ctx.round for ctx in planner_runs] == [0, 0]
    answered = planner_runs[1].question
    assert answered is not None
    assert (answered.answer, answered.answered_by) == ("EUR", "alice")
    async with session_factory() as session:
        stored = await session.get(Question, question.id)
    assert stored is not None
    assert (stored.answer, stored.answered_by) == ("EUR", "alice")
    assert stored.answered_at is not None


async def test_an_answer_to_another_question_is_ignored(harness: Harness, stages: ScriptedStages) -> None:
    stages.script = {(Stage.PLANNER, 0): [NeedsInfo(question="which currency?")]}
    item_id = await harness.accept()
    await harness.drain()

    await harness.signal(item_id, Answer(question_id=str(uuid.uuid4()), text="EUR", answered_by="alice"))

    item = await harness.item(item_id)
    assert (item.status, item.next_status) == (WorkItemStatus.NEEDS_INFO, None)
    assert (await harness.decisions(item_id))[-1] == "ignored: answer while NEEDS_INFO"


async def test_cancel_ends_the_item_and_a_late_outcome_is_ignored(
    harness: Harness, stages: ScriptedStages
) -> None:
    holder: list[uuid.UUID] = []

    async def cancel_while_running(ctx: object) -> None:
        # the client cancels while the planner is still working
        await harness.apply(holder[0], Cancel(by="alice", reason="not needed"))

    item_id = await harness.accept()
    holder.append(item_id)
    stages.before_run = cancel_while_running
    await harness.drain()

    item = await harness.item(item_id)
    assert (item.status, item.next_status, item.reason) == (WorkItemStatus.CANCELLED, None, "cancelled")
    (run,) = await harness.runs(item_id)
    assert run.status == StageRunStatus.ABANDONED
    events = await harness.events(item_id)
    assert events[-1] == ("failed", {"reason": "cancelled", "detail": "not needed"})
    assert [event_type for event_type, _ in events] == ["accepted", "failed"]
    assert (await harness.decisions(item_id))[-2:] == ["cancelled", "ignored: stale reproduced outcome"]
    assert len(stages.contexts) == 1


async def test_cancel_clears_a_queued_move(harness: Harness) -> None:
    item_id = await harness.accept()

    await harness.apply(item_id, Cancel(by="alice", reason="changed my mind"))
    await harness.drain()

    item = await harness.item(item_id)
    assert (item.status, item.next_status, item.queued_at) == (WorkItemStatus.CANCELLED, None, None)
    assert await harness.runs(item_id) == []


async def test_a_stage_error_is_retried_once(harness: Harness, stages: ScriptedStages) -> None:
    stages.script = {(Stage.PLANNER, 0): [RuntimeError("token=hunter2")]}
    item_id = await harness.accept()
    await harness.drain()

    assert (await harness.item(item_id)).status == WorkItemStatus.PR_OPEN
    first, second = (run for run in await harness.runs(item_id) if run.stage == "planner")
    assert (first.attempt, first.status) == (1, StageRunStatus.FAILED)
    # the error names the exception class only; its message could hold a secret
    assert first.result == {"kind": "error", "detail": "RuntimeError"}
    assert (second.attempt, second.status) == (2, StageRunStatus.SUCCEEDED)


async def test_a_second_stage_error_ends_the_item(harness: Harness, stages: ScriptedStages) -> None:
    # the Dev Lead's retry after the error is the same round (a round is one run of the Dev team)
    stages.script = {(Stage.CODER, 1): [RuntimeError("one"), ValueError("two")]}
    item_id = await harness.accept()
    await harness.drain()

    item = await harness.item(item_id)
    assert (item.status, item.reason, item.reason_detail) == (
        WorkItemStatus.FAILED,
        "stage_error",
        "coder: ValueError",
    )
    assert (await harness.events(item_id))[-1] == (
        "failed",
        {"reason": "stage_error", "detail": "coder: ValueError"},
    )


class _ExpiresAtOnce:
    """The `asyncio` the stage runner sees, whose `wait_for` times out as soon as the runner is waiting.

    The runner's own timeout is a number of seconds on the wall clock; this keeps the test off it.
    """

    def __getattr__(self, name: str) -> object:
        return getattr(asyncio, name)

    @staticmethod
    async def wait_for(awaitable: Awaitable[object], timeout: float) -> object:  # noqa: ASYNC109 asyncio.wait_for's signature
        task = asyncio.ensure_future(awaitable)
        await asyncio.sleep(0)  # the runner starts and blocks
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        raise TimeoutError


async def test_a_runner_that_overruns_the_timeout_is_an_error(
    harness: Harness, stages: ScriptedStages, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def hang(ctx: object) -> None:
        await asyncio.Event().wait()

    stages.before_run = hang
    # stage runs go through the work item's graph: its runner holds the stage timeout
    monkeypatch.setattr(graph_runner, "asyncio", _ExpiresAtOnce())
    item_id = await harness.accept()
    await harness.drain()

    item = await harness.item(item_id)
    assert (item.status, item.reason_detail) == (WorkItemStatus.FAILED, "pre_qa: TimeoutError")
    assert [run.attempt for run in await harness.runs(item_id)] == [1, 2]


async def test_a_failed_stage_ends_the_item(harness: Harness, stages: ScriptedStages) -> None:
    stages.script = {(Stage.CODER, 1): Failed(reason="stage_not_built")}
    item_id = await harness.accept()
    await harness.drain()

    item = await harness.item(item_id)
    assert (item.status, item.reason, item.reason_detail) == (
        WorkItemStatus.FAILED,
        "stage_failed",
        "coder: stage_not_built",
    )
    (run,) = (run for run in await harness.runs(item_id) if run.stage == "coder")
    assert run.status == StageRunStatus.FAILED


async def test_closing_the_pull_request_ends_the_item(harness: Harness) -> None:
    item_id = await harness.accept()
    await harness.drain()

    await harness.signal(item_id, PrClosed(by="alice"))

    assert (await harness.item(item_id)).status == WorkItemStatus.CLOSED
    assert (await harness.events(item_id))[-1] == ("closed", {"pr_url": PR_URL, "closed_by": "alice"})


async def test_a_late_signal_after_the_end_is_ignored(harness: Harness) -> None:
    item_id = await harness.accept()
    await harness.drain()
    await harness.signal(item_id, PrMerged(by="alice"))

    await harness.signal(item_id, CiResult(state="red"))

    assert (await harness.item(item_id)).status == WorkItemStatus.RESOLVED
    assert (await harness.decisions(item_id))[-1] == "ignored: ci while RESOLVED"


async def test_a_signal_for_an_unknown_item_does_nothing(harness: Harness) -> None:
    await harness.signal(uuid.uuid4(), PrMerged(by="alice"))


async def test_an_outcome_for_an_unknown_run_does_nothing(harness: Harness) -> None:
    applied = await on_stage_result(
        harness.factory,
        stage_run_id=uuid.uuid4(),
        outcome=Clean(),
        settings=harness.settings,
        dispatcher=harness.dispatcher,
    )

    assert applied is False


async def test_a_run_is_executed_only_once(harness: Harness, stages: ScriptedStages) -> None:
    item_id = await harness.accept()
    (run_id,) = await harness.admit()

    results = [
        await execute_stage_run(
            harness.factory,
            stage_run_id=run_id,
            registry=stages.registry(),
            settings=harness.settings,
            dispatcher=harness.dispatcher,
        )
        for _ in range(2)
    ]

    assert results == [True, False]
    assert len(stages.runs_of(Stage.PRE_QA)) == 1
    assert (await harness.item(item_id)).next_status == WorkItemStatus.PLANNING
