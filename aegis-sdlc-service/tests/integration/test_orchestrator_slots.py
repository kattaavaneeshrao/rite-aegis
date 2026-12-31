"""Work slots: at most CONCURRENT_WORK_ITEMS items hold one, and `admit` is the only way in."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable

import pytest
import sqlalchemy as sa

from aegis_sdlc.core.domain import ACTIVE_STATUSES, StageRunStatus, WorkItemStatus
from aegis_sdlc.models.tables import StageRun, WorkItem
from aegis_sdlc.pipeline import service
from aegis_sdlc.pipeline.outcomes import (
    Cancel,
    ChangeReady,
    CiResult,
    Clean,
    NeedsInfo,
    NoBlockers,
    Passed,
    PlanReady,
    PrMerged,
    Reproduced,
    StageOutcome,
)
from tests.fakes.harness import Harness

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("verified_step_log")]

# the outcomes that carry an item from PRE_QA to the point where it waits to enter PR_OPEN
TO_PUBLISH: list[StageOutcome] = [
    Reproduced(cause="code", evidence="the total drops the last item"),
    PlanReady(plan="p", reproducible=True),
    ChangeReady(summary="s", files=["a"]),
    Passed(summary="ok"),
    Clean(),
    NoBlockers(findings=[]),
]


async def _accept_three(harness: Harness) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    first, second, third = [await harness.accept() for _ in range(3)]
    harness.dispatcher.queue.clear()
    await harness.admit()
    return first, second, third


async def _status(harness: Harness, item_id: uuid.UUID) -> WorkItemStatus:
    return WorkItemStatus((await harness.item(item_id)).status)


async def _advance(harness: Harness, item_id: uuid.UUID, outcome: StageOutcome) -> None:
    await harness.report(item_id, outcome)
    await harness.admit()


async def test_the_third_item_waits_for_a_slot(harness: Harness) -> None:
    first, second, third = await _accept_three(harness)

    assert [await _status(harness, i) for i in (first, second, third)] == [
        WorkItemStatus.PRE_QA,
        WorkItemStatus.PRE_QA,
        WorkItemStatus.ACCEPTED,
    ]
    waiting = await harness.item(third)
    assert waiting.next_status == WorkItemStatus.PRE_QA
    assert await harness.runs(third) == []


async def test_an_item_moving_between_active_stages_keeps_its_slot(harness: Harness) -> None:
    first, _, third = await _accept_three(harness)

    for outcome in TO_PUBLISH[:3]:
        await _advance(harness, first, outcome)

    assert await _status(harness, first) == WorkItemStatus.TESTING
    assert await _status(harness, third) == WorkItemStatus.ACCEPTED


async def _free_by_question(harness: Harness, item_id: uuid.UUID) -> None:
    await _advance(harness, item_id, NeedsInfo(question="which?"))


async def _free_by_publishing(harness: Harness, item_id: uuid.UUID) -> None:
    for outcome in TO_PUBLISH:
        await _advance(harness, item_id, outcome)


async def _free_by_cancel(harness: Harness, item_id: uuid.UUID) -> None:
    await harness.apply(item_id, Cancel(by="alice", reason="no"))
    await harness.admit()


@pytest.mark.parametrize(
    ("free", "status"),
    [
        (_free_by_question, WorkItemStatus.NEEDS_INFO),
        (_free_by_publishing, WorkItemStatus.PR_OPEN),
        (_free_by_cancel, WorkItemStatus.CANCELLED),
    ],
    ids=["needs_info", "pr_open", "end"],
)
async def test_a_slot_freed_by_the_first_item_goes_to_the_waiting_one(
    harness: Harness,
    free: Callable[[Harness, uuid.UUID], Awaitable[None]],
    status: WorkItemStatus,
) -> None:
    first, _, third = await _accept_three(harness)
    harness.dispatcher.queue.clear()

    await free(harness, first)

    assert await _status(harness, first) == status
    # leaving a slot wakes `admit`; run that wake-up
    assert harness.dispatcher.admits_queued >= 1
    await harness.admit()
    assert await _status(harness, third) == WorkItemStatus.PRE_QA
    (run,) = await harness.runs(third)
    assert run.stage == "pre_qa"


async def test_an_item_finished_by_admit_into_pr_open_frees_its_slot_for_another_pass(
    harness: Harness,
) -> None:
    first, _, third = await _accept_three(harness)
    for outcome in TO_PUBLISH:
        await harness.report(first, outcome)
        harness.dispatcher.queue.clear()
        await harness.admit()

    # admitting REVIEWING -> PR_OPEN released a slot, so admit asks to run again
    assert await _status(harness, first) == WorkItemStatus.PR_OPEN
    assert harness.dispatcher.admits_queued == 1
    assert await _status(harness, third) == WorkItemStatus.ACCEPTED


async def test_concurrent_admits_never_exceed_the_limit(harness: Harness) -> None:
    for _ in range(5):
        await harness.accept()
    harness.dispatcher.queue.clear()

    results = await asyncio.gather(*(harness.admit() for _ in range(6)))

    assert sum(len(run_ids) for run_ids in results) == 2
    async with harness.factory() as session:
        active = await session.scalar(
            sa.select(sa.func.count())
            .select_from(WorkItem)
            .where(WorkItem.status.in_([s.value for s in ACTIVE_STATUSES]))
        )
        runs = await session.scalar(sa.select(sa.func.count()).select_from(StageRun))
        waiting = await session.scalar(
            sa.select(sa.func.count()).select_from(WorkItem).where(WorkItem.next_status.is_not(None))
        )
    assert (active, runs, waiting) == (2, 2, 3)


async def test_candidates_are_admitted_oldest_first(harness: Harness) -> None:
    first, second, third = [await harness.accept() for _ in range(3)]
    harness.dispatcher.queue.clear()

    await harness.admit()

    assert [await _status(harness, i) for i in (first, second, third)] == [
        WorkItemStatus.PRE_QA,
        WorkItemStatus.PRE_QA,
        WorkItemStatus.ACCEPTED,
    ]


async def test_a_merged_item_is_admitted_to_its_deployment_check_while_every_slot_is_taken(
    harness: Harness,
) -> None:
    # a done item holds no slot; then the merge comes
    merged = await harness.accept()
    await harness.drain()
    await harness.signal(merged, CiResult(state="green"))
    assert await _status(harness, merged) == WorkItemStatus.DONE

    # two other items take both slots
    first, second = await harness.accept(), await harness.accept()
    harness.dispatcher.queue.clear()
    await harness.admit()
    assert [await _status(harness, i) for i in (first, second)] == [
        WorkItemStatus.PRE_QA,
        WorkItemStatus.PRE_QA,
    ]

    # the merge arrives with no slot free: the deployment check is queued, and a third item waits behind it
    await harness.apply(merged, PrMerged(by="alice"))
    await harness.wake()
    waiting = await harness.item(merged)
    assert (waiting.status, waiting.next_status) == (WorkItemStatus.MERGED, WorkItemStatus.DEPLOYING)
    third = await harness.accept()

    await harness.admit()

    # the merged item moves into DEPLOYING without a slot; the third item still needs one and does not get it
    item = await harness.item(merged)
    assert (item.status, item.next_status) == (WorkItemStatus.DEPLOYING, None)
    (deployment,) = [run for run in await harness.runs(merged) if run.stage == "deploy_checker"]
    assert deployment.status == StageRunStatus.DISPATCHED
    assert [await _status(harness, i) for i in (first, second, third)] == [
        WorkItemStatus.PRE_QA,
        WorkItemStatus.PRE_QA,
        WorkItemStatus.ACCEPTED,
    ]


async def test_admit_with_nothing_queued_does_nothing(harness: Harness) -> None:
    assert (
        await service.admit(harness.factory, settings=harness.settings, dispatcher=harness.dispatcher) == []
    )
    assert not harness.dispatcher.queue
