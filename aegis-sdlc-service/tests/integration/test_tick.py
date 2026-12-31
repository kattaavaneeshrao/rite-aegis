"""The scheduled tick: one test per check, with the clock moved by passing `now`."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa

from aegis_sdlc.core.domain import Stage, StageRunStatus, WorkItemStatus
from aegis_sdlc.models.tables import Question, StageRun, WorkItem
from aegis_sdlc.pipeline import tick as ticks
from aegis_sdlc.pipeline.outcomes import (
    ChangeReady,
    CiResult,
    Clean,
    NeedsInfo,
    NoBlockers,
    Passed,
    PlanReady,
    Reproduced,
    StageOutcome,
)
from aegis_sdlc.schemas.work_items import WorkItemRequest
from aegis_sdlc.services.intake import submit
from aegis_sdlc.tasks import intake as intake_tasks
from tests.fakes.harness import Harness
from tests.support import CLIENT_ID, valid_request

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("verified_step_log")]

HOUR = timedelta(hours=1)


def _later(**delta: float) -> datetime:
    return datetime.now(UTC) + timedelta(**delta)


async def test_lost_intake_is_dispatched_again(harness: Harness) -> None:
    async with harness.factory() as session:
        result = await submit(
            session,
            client_id=CLIENT_ID,
            idempotency_key="lost",
            request=WorkItemRequest.model_validate(valid_request()),
        )
        await session.commit()

    fresh = await ticks.redispatch_lost_intake(harness.factory, dispatcher=harness.dispatcher, now=_later())
    stuck = await ticks.redispatch_lost_intake(
        harness.factory, dispatcher=harness.dispatcher, now=_later(seconds=ticks.LOST_INTAKE_SECONDS + 5)
    )

    assert (fresh, stuck) == (0, 1)
    assert harness.dispatcher.intake_checks == [result.item.id]

    # sent once; not again on the next ticks until the interval has passed since that send
    resent_at = _later(seconds=ticks.LOST_INTAKE_SECONDS + 5)
    for minutes in (1, 2, 5):
        assert (
            await ticks.redispatch_lost_intake(
                harness.factory, dispatcher=harness.dispatcher, now=resent_at + timedelta(minutes=minutes)
            )
            == 0
        )
    again = await ticks.redispatch_lost_intake(
        harness.factory,
        dispatcher=harness.dispatcher,
        now=resent_at + timedelta(seconds=ticks.LOST_INTAKE_SECONDS + 5),
    )
    assert again == 1
    assert harness.dispatcher.intake_checks == [result.item.id, result.item.id]


async def test_lost_dispatch_sends_the_stage_run_again(harness: Harness) -> None:
    item_id = await harness.accept()
    (run_id,) = await harness.admit()
    harness.dispatcher.queue.clear()

    fresh = await ticks.redispatch_lost_stage_runs(
        harness.factory, dispatcher=harness.dispatcher, now=_later()
    )
    stuck = await ticks.redispatch_lost_stage_runs(
        harness.factory, dispatcher=harness.dispatcher, now=_later(seconds=ticks.LOST_DISPATCH_SECONDS + 5)
    )

    assert (fresh, stuck) == (0, 1)

    # sent once; not again on the next ticks until the interval has passed since that send
    resent_at = _later(seconds=ticks.LOST_DISPATCH_SECONDS + 5)
    for seconds in (60, 120, 240):
        assert (
            await ticks.redispatch_lost_stage_runs(
                harness.factory, dispatcher=harness.dispatcher, now=resent_at + timedelta(seconds=seconds)
            )
            == 0
        )
    again = await ticks.redispatch_lost_stage_runs(
        harness.factory,
        dispatcher=harness.dispatcher,
        now=resent_at + timedelta(seconds=ticks.LOST_DISPATCH_SECONDS + 5),
    )
    assert again == 1
    assert len(harness.dispatcher.queue) == 2
    harness.dispatcher.queue.popleft()
    await harness.drain()
    assert len(harness.stages.runs_of(Stage.PRE_QA)) == 1
    assert [run.id for run in await harness.runs(item_id) if run.stage == "pre_qa"] == [run_id]


async def test_a_stage_that_overruns_its_deadline_is_retried_once_then_fails(harness: Harness) -> None:
    item_id = await harness.accept()
    await harness.admit()
    deadline = _later(minutes=-1)

    await harness.mark_running(item_id, deadline)
    first = await ticks.time_out_stage_runs(
        harness.factory, settings=harness.settings, dispatcher=harness.dispatcher, now=_later()
    )
    await harness.admit()
    assert (await harness.item(item_id)).status == WorkItemStatus.PRE_QA
    await harness.mark_running(item_id, deadline)
    second = await ticks.time_out_stage_runs(
        harness.factory, settings=harness.settings, dispatcher=harness.dispatcher, now=_later()
    )

    assert (first, second) == (1, 1)
    item = await harness.item(item_id)
    assert (item.status, item.reason, item.reason_detail) == (
        WorkItemStatus.FAILED,
        "stage_error",
        "pre_qa: timeout",
    )
    # the retry sends the same run again (the graph continues the step from its checkpoint), as attempt 2
    runs = await harness.runs(item_id)
    assert [(run.attempt, run.status, run.result) for run in runs] == [
        (2, StageRunStatus.FAILED, {"kind": "error", "detail": "timeout"}),
    ]


async def test_nothing_is_timed_out_before_its_deadline(harness: Harness) -> None:
    item_id = await harness.accept()
    await harness.admit()
    await harness.mark_running(item_id, _later(minutes=30))

    count = await ticks.time_out_stage_runs(
        harness.factory, settings=harness.settings, dispatcher=harness.dispatcher, now=_later()
    )

    assert count == 0


async def test_an_overrun_that_cannot_be_applied_is_abandoned(harness: Harness) -> None:
    item_id = await harness.accept()
    await harness.admit()
    run_id = await harness.mark_running(item_id, _later(minutes=-1))
    async with harness.factory() as session, session.begin():
        # the item ended without anyone abandoning the run
        await session.execute(
            sa.update(WorkItem).where(WorkItem.id == item_id).values(status=WorkItemStatus.FAILED.value)
        )

    await ticks.time_out_stage_runs(
        harness.factory, settings=harness.settings, dispatcher=harness.dispatcher, now=_later()
    )

    async with harness.factory() as session:
        run = await session.get(StageRun, run_id)
    assert run is not None
    assert run.status == StageRunStatus.ABANDONED


async def _ask(harness: Harness) -> tuple[uuid.UUID, Question]:
    harness.stages.script = {(Stage.PLANNER, 0): [NeedsInfo(question="which currency?")]}
    item_id = await harness.accept()
    await harness.drain()
    async with harness.factory() as session:
        question = await session.scalar(sa.select(Question).where(Question.work_item_id == item_id))
    assert question is not None
    return item_id, question


async def test_an_unanswered_question_is_reminded_then_the_item_fails(harness: Harness) -> None:
    item_id, question = await _ask(harness)
    asked = question.asked_at

    async def run(at: datetime) -> tuple[int, int]:
        return await ticks.process_questions(
            harness.factory, settings=harness.settings, dispatcher=harness.dispatcher, now=at
        )

    assert await run(asked + 23 * HOUR) == (0, 0)
    assert await run(asked + 25 * HOUR) == (1, 0)
    assert await run(asked + 26 * HOUR) == (0, 0)  # reminded an hour ago
    assert await run(asked + 50 * HOUR) == (1, 0)
    reminders = [data for event_type, data in await harness.events(item_id) if event_type == "needs_info"]
    assert [data["reminder"] for data in reminders] == [False, True, True]
    assert {data["question_id"] for data in reminders} == {str(question.id)}
    async with harness.factory() as session:
        stored = await session.get(Question, question.id)
    assert stored is not None
    assert (stored.reminders_sent, stored.last_reminded_at) == (2, asked + 50 * HOUR)

    assert await run(asked + 73 * HOUR) == (0, 1)
    # the timeout is kept for the item's graph: the Supervisor decides on it when the graph wakes
    await harness.wake()

    item = await harness.item(item_id)
    assert (item.status, item.reason) == (WorkItemStatus.FAILED, "no_answer")
    assert (await harness.events(item_id))[-1][1]["reason"] == "no_answer"


async def test_an_answered_question_is_not_reminded(harness: Harness) -> None:
    _, question = await _ask(harness)
    async with harness.factory() as session, session.begin():
        await session.execute(
            sa.update(Question).where(Question.id == question.id).values(answered_at=datetime.now(UTC))
        )

    result = await ticks.process_questions(
        harness.factory,
        settings=harness.settings,
        dispatcher=harness.dispatcher,
        now=question.asked_at + 100 * HOUR,
    )

    assert result == (0, 0)


async def test_a_reminder_is_not_sent_if_the_item_moved_on(harness: Harness) -> None:
    item_id, question = await _ask(harness)
    async with harness.factory() as session, session.begin():
        await session.execute(
            sa.update(WorkItem).where(WorkItem.id == item_id).values(status=WorkItemStatus.CODING.value)
        )

    result = await ticks.process_questions(
        harness.factory,
        settings=harness.settings,
        dispatcher=harness.dispatcher,
        now=question.asked_at + 25 * HOUR,
    )

    assert result == (0, 0)


async def test_ci_that_never_reports_fails_the_item(harness: Harness) -> None:
    item_id = await harness.accept()
    await harness.drain()
    published = max(run.finished_at for run in await harness.runs(item_id) if run.finished_at is not None)

    async def run(at: datetime) -> int:
        return await ticks.expire_ci_waits(
            harness.factory, settings=harness.settings, dispatcher=harness.dispatcher, now=at
        )

    assert await run(published + 5 * HOUR) == 0
    assert await run(published + 7 * HOUR) == 1
    await harness.wake()

    item = await harness.item(item_id)
    assert (item.status, item.reason) == (WorkItemStatus.FAILED, "ci_timeout")
    assert (await harness.events(item_id))[-1][0] == "failed"
    assert await run(published + 8 * HOUR) == 0


TO_PUBLISH: list[StageOutcome] = [
    Reproduced(cause="code", evidence="the total drops the last item"),
    PlanReady(plan="p", reproducible=True),
    ChangeReady(summary="s", files=["a"]),
    Passed(summary="ok"),
    Clean(),
    NoBlockers(findings=[]),
]


async def test_a_publish_in_flight_is_not_a_wait_for_ci(harness: Harness) -> None:
    item_id = await harness.accept()
    await harness.drain()
    await harness.apply(item_id, CiResult(state="red", detail="boom"))
    harness.dispatcher.queue.clear()
    await harness.admit()  # round 2 coding starts, then everything up to the second publish waits
    for outcome in TO_PUBLISH[2:]:
        await harness.report(item_id, outcome)
        await harness.admit()
    item = await harness.item(item_id)
    assert (item.status, item.pr_url is not None) == (WorkItemStatus.PR_OPEN, True)

    count = await ticks.expire_ci_waits(
        harness.factory, settings=harness.settings, dispatcher=harness.dispatcher, now=_later(hours=100)
    )

    assert count == 0


async def test_tick_runs_every_check_and_admits(harness: Harness) -> None:
    item_id = await harness.accept()
    harness.dispatcher.queue.clear()

    result = await ticks.tick(
        harness.factory, settings=harness.settings, dispatcher=harness.dispatcher, now=_later()
    )

    assert result == ticks.TickResult(admitted=1)
    assert (await harness.item(item_id)).status == WorkItemStatus.PRE_QA


def test_a_retrying_intake_is_never_mistaken_for_a_lost_one() -> None:
    chain = sum(intake_tasks.RETRY_BASE_SECONDS * 2**attempt for attempt in range(intake_tasks.MAX_RETRIES))

    assert chain < ticks.LOST_INTAKE_SECONDS
