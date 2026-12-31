"""`record_git_signal`: what the Git host adapter calls."""

from __future__ import annotations

import uuid

import pytest

from aegis_sdlc.core.domain import WorkItemStatus
from aegis_sdlc.pipeline.outcomes import CiResult, PrClosed, PrMerged
from aegis_sdlc.pipeline.signals import record_git_signal
from tests.fakes.harness import Harness

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("verified_step_log")]


async def _published(harness: Harness) -> tuple[uuid.UUID, uuid.UUID]:
    item_id = await harness.accept()
    await harness.drain()
    item = await harness.item(item_id)
    assert item.repository_id is not None
    assert (item.status, item.pr_number) == (WorkItemStatus.PR_OPEN, 7)
    return item_id, item.repository_id


async def _record(
    harness: Harness, repository_id: uuid.UUID, pr_number: int, signal: CiResult | PrMerged | PrClosed
) -> bool:
    recorded = await record_git_signal(
        harness.factory,
        repository_id=repository_id,
        pr_number=pr_number,
        signal=signal,
        settings=harness.settings,
        dispatcher=harness.dispatcher,
    )
    # the signal is kept for the item's graph: the Supervisor decides on it when the graph wakes
    await harness.wake()
    return recorded


async def test_green_ci_on_the_right_pull_request_finishes_the_item(harness: Harness) -> None:
    item_id, repository_id = await _published(harness)

    assert await _record(harness, repository_id, 7, CiResult(state="green"))

    assert (await harness.item(item_id)).status == WorkItemStatus.DONE
    assert (await harness.events(item_id))[-1][0] == "done"


async def test_red_ci_sends_the_item_back_to_coding(harness: Harness) -> None:
    item_id, repository_id = await _published(harness)

    await _record(harness, repository_id, 7, CiResult(state="red", detail="lint"))
    await harness.drain()

    item = await harness.item(item_id)
    assert (item.status, item.round) == (WorkItemStatus.PR_OPEN, 2)


async def test_an_unknown_pull_request_is_ignored_without_a_trace(harness: Harness) -> None:
    item_id, repository_id = await _published(harness)
    before = await harness.decisions(item_id)

    assert not await _record(harness, repository_id, 999, CiResult(state="green"))
    assert not await _record(harness, uuid.uuid4(), 7, CiResult(state="green"))

    assert await harness.decisions(item_id) == before
    assert (await harness.item(item_id)).status == WorkItemStatus.PR_OPEN


async def test_merged_and_closed_end_the_item(harness: Harness) -> None:
    merged, repository_id = await _published(harness)
    await _record(harness, repository_id, 7, PrMerged(by="alice"))
    assert (await harness.item(merged)).status == WorkItemStatus.MERGED

    closed, repository_id = await _published(harness)
    await _record(harness, repository_id, 7, PrClosed(by="alice"))

    # two items share pull request 7 in this fake; the newest one owns it
    assert (await harness.item(closed)).status == WorkItemStatus.CLOSED
    # the next drain (the second item's intake) ran the merged item's deployment check and Post QA
    assert (await harness.item(merged)).status == WorkItemStatus.RESOLVED
