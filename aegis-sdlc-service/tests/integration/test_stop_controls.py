"""Stop controls: a stop pauses admission, never the work already running."""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_sdlc.core.domain import WorkItemStatus
from aegis_sdlc.pipeline.outcomes import Cancel
from aegis_sdlc.repositories import clients as clients_repo
from aegis_sdlc.schemas.work_items import WorkItemRequest
from aegis_sdlc.services import control
from aegis_sdlc.services.intake import run_checks, submit
from tests.fakes.harness import Harness
from tests.support import CLIENT_ID, FakeAdapter, valid_request

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("verified_step_log")]


async def _stop(harness: Harness, *, by: str = "ops") -> None:
    await control.set_global_stop(
        harness.factory, stopped=True, by=by, reason="incident", dispatcher=harness.dispatcher
    )


async def _resume(harness: Harness) -> None:
    await control.set_global_stop(
        harness.factory, stopped=False, by="ops", reason=None, dispatcher=harness.dispatcher
    )


async def _control_log(harness: Harness) -> list[tuple[str, str]]:
    async with harness.factory() as session:
        rows = await session.execute(
            sa.text(
                "SELECT decision, rationale FROM step_log WHERE stage = 'control' AND work_item_id IS NULL ORDER BY id"
            )
        )
        return [(row.decision, row.rationale) for row in rows]


async def test_nothing_is_admitted_while_everything_is_stopped(harness: Harness) -> None:
    item_id = await harness.accept()
    await _stop(harness)

    await harness.drain()

    item = await harness.item(item_id)
    assert (item.status, item.next_status) == (WorkItemStatus.ACCEPTED, WorkItemStatus.PRE_QA)
    assert await harness.runs(item_id) == []


async def test_a_run_in_flight_finishes_and_its_next_step_waits(harness: Harness) -> None:
    item_id = await harness.accept()
    await harness.admit()
    await _stop(harness)

    await harness.drain()

    item = await harness.item(item_id)
    assert len(harness.stages.contexts) == 1
    # the Pre QA outcome was applied, but entering the next stage waits for the resume
    assert (item.status, item.next_status) == (WorkItemStatus.PRE_QA, WorkItemStatus.PLANNING)

    await _resume(harness)
    assert harness.dispatcher.admits_queued == 1
    await harness.drain()

    assert (await harness.item(item_id)).status == WorkItemStatus.PR_OPEN


async def test_intake_signals_and_answers_still_work_while_stopped(harness: Harness) -> None:
    await _stop(harness)
    item_id = await harness.accept()

    await harness.signal(item_id, Cancel(by="alice", reason="no"))

    assert (await harness.item(item_id)).status == WorkItemStatus.CANCELLED


async def test_stop_and_resume_are_logged(harness: Harness) -> None:
    await _stop(harness, by="bob")
    await _resume(harness)

    assert await _control_log(harness) == [("stop all work", "incident"), ("resume all work", "resumed")]
    async with harness.factory() as session:
        row = (await session.execute(sa.text("SELECT stopped, reason, changed_by FROM control"))).one()
    assert (row.stopped, row.reason, row.changed_by) == (False, None, "ops")


async def _other_client_item(harness: Harness, db_session: AsyncSession, jwks_url: str) -> uuid.UUID:
    await clients_repo.add(
        db_session, client_id="other", name="Other", webhook_url="https://o.test/h", jwks_url=jwks_url
    )
    await clients_repo.add_repository(
        db_session, client_id="other", owner="acme", name="shop", default_base_branch="main"
    )
    await db_session.commit()
    async with harness.factory() as session:
        result = await submit(
            session,
            client_id="other",
            idempotency_key="o-1",
            request=WorkItemRequest.model_validate(valid_request()),
        )
        await session.commit()
    await run_checks(
        harness.factory, work_item_id=result.item.id, adapter=FakeAdapter(), settings=harness.settings
    )
    return result.item.id


async def test_a_client_stop_affects_only_that_clients_items(
    harness: Harness, db_session: AsyncSession, aegis_jwks_url: str
) -> None:
    mine = await harness.accept()
    theirs = await _other_client_item(harness, db_session, aegis_jwks_url)
    harness.dispatcher.queue.clear()

    assert await control.set_client_stop(
        harness.factory,
        client_id=CLIENT_ID,
        stopped=True,
        by="ops",
        reason="abuse",
        dispatcher=harness.dispatcher,
    )
    await harness.admit()

    assert (await harness.item(mine)).status == WorkItemStatus.ACCEPTED
    assert (await harness.item(theirs)).status == WorkItemStatus.PRE_QA

    assert await control.set_client_stop(
        harness.factory,
        client_id=CLIENT_ID,
        stopped=False,
        by="ops",
        reason=None,
        dispatcher=harness.dispatcher,
    )
    assert harness.dispatcher.admits_queued == 1
    await harness.admit()

    assert (await harness.item(mine)).status == WorkItemStatus.PRE_QA
    assert [d for d, _ in await _control_log(harness)] == ["stop client aegis", "resume client aegis"]


async def test_stopping_an_unknown_client_changes_nothing(harness: Harness) -> None:
    assert not await control.set_client_stop(
        harness.factory, client_id="ghost", stopped=True, by="ops", reason="x", dispatcher=harness.dispatcher
    )
    assert await _control_log(harness) == []
