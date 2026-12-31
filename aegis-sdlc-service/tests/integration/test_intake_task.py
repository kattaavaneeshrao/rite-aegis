"""The Celery task, run eagerly: no worker, but the real retry logic and the real database."""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path

import httpx
import pytest
import respx
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.core.config import get_settings
from aegis_sdlc.core.domain import RejectionReason, WorkItemStatus
from aegis_sdlc.integrations.clients.aegis import acceptance_check_digest
from aegis_sdlc.models.tables import WorkItem
from aegis_sdlc.repositories import clients as clients_repo
from aegis_sdlc.schemas.work_items import WorkItemRequest
from aegis_sdlc.security.jws import body_hash, verify_token
from aegis_sdlc.security.keys import LocalKeySigner
from aegis_sdlc.services.intake import submit
from aegis_sdlc.tasks import intake as intake_tasks
from tests.support import CLIENT_ID, RecordingDispatcher, valid_request

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("verified_step_log")]

APPROVAL_URL = "http://aegis.test/api/v1/sdlc/approvals/APPR-1"


@pytest.fixture
def dispatcher(monkeypatch: pytest.MonkeyPatch) -> RecordingDispatcher:
    recorder = RecordingDispatcher()
    monkeypatch.setattr(intake_tasks, "CeleryDispatcher", lambda: recorder)
    return recorder


@pytest.fixture(autouse=True)
def task_environment(monkeypatch: pytest.MonkeyPatch, signing_key_file: Path) -> None:
    """Tasks read the environment, as a worker does; point it at this test's key."""
    monkeypatch.setenv("SDLC_SIGNING_KEY_FILE", str(signing_key_file))
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def fast_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(intake_tasks, "RETRY_BASE_SECONDS", 0)


async def _new_item(factory: async_sessionmaker[AsyncSession]) -> uuid.UUID:
    async with factory() as session:
        result = await submit(
            session,
            client_id=CLIENT_ID,
            idempotency_key="k1",
            request=WorkItemRequest.model_validate(valid_request()),
        )
        await session.commit()
        return result.item.id


async def _run_task(item_id: uuid.UUID) -> None:
    # a worker has no running event loop, and the task starts its own
    result = await asyncio.to_thread(intake_tasks.check_work_item.apply, args=(str(item_id),))
    assert result.successful()


async def _status(factory: async_sessionmaker[AsyncSession], item_id: uuid.UUID) -> WorkItem:
    async with factory() as session:
        item = await session.get(WorkItem, item_id)
        assert item is not None
        return item


def _approval(**overrides: object) -> httpx.Response:
    data = {
        "approval_id": "APPR-1",
        "incident_id": "INC-1",
        "approver": "alice@example.com",
        "requester": "bob@example.com",
        "recorded_in_ledger": True,
        # what was approved: the same facts as `valid_request()`
        "repository": {"host": "github", "owner": "acme", "name": "shop"},
        "base_branch": "main",
        "plan_id": "PLAN-1",
        "diagnosis_id": "DIAG-1",
        "environment": "",
        "acceptance_check_sha256": acceptance_check_digest(
            "the checkout total no longer drops the last item"
        ),
    }
    data.update(overrides)
    return httpx.Response(200, json={"success": True, "data": data})


@respx.mock
async def test_task_accepts_a_recorded_approval_and_enqueues_the_event_after_commit(
    seeded: str, session_factory: async_sessionmaker[AsyncSession], dispatcher: RecordingDispatcher
) -> None:
    route = respx.get(APPROVAL_URL).mock(return_value=_approval())
    item_id = await _new_item(session_factory)

    await _run_task(item_id)

    item = await _status(session_factory, item_id)
    assert item.status == WorkItemStatus.ACCEPTED
    assert route.call_count == 1
    async with session_factory() as session:
        event_ids = list((await session.scalars(sa.text("SELECT event_id FROM work_item_events"))).all())
    assert dispatcher.deliveries == event_ids
    assert len(event_ids) == 1
    # the accepted item is queued for Pre QA, and admission is requested only after the commit
    assert item.next_status == WorkItemStatus.PRE_QA
    assert dispatcher.admits == 1


@respx.mock
async def test_task_sends_a_token_aegis_can_verify(
    seeded: str,
    session_factory: async_sessionmaker[AsyncSession],
    dispatcher: RecordingDispatcher,
    signing_key_file: Path,
) -> None:
    route = respx.get(APPROVAL_URL).mock(return_value=_approval())
    await _run_task(await _new_item(session_factory))

    signer = LocalKeySigner.from_file(signing_key_file, "sdlc-1", "test")
    token = route.calls.last.request.headers["authorization"].removeprefix("Bearer ")
    claims = verify_token(
        token,
        {"keys": [signer.public_jwk()]},
        expected_iss="aegis-sdlc",
        expected_aud="aegis",
        body=b"",
        max_lifetime=60,
        skew=30,
    )
    assert claims["bh"] == body_hash(b"")


@respx.mock
async def test_task_retries_while_aegis_is_down_then_rejects_as_unverifiable(
    seeded: str, session_factory: async_sessionmaker[AsyncSession], dispatcher: RecordingDispatcher
) -> None:
    route = respx.get(APPROVAL_URL).mock(return_value=httpx.Response(503))
    item_id = await _new_item(session_factory)

    await _run_task(item_id)

    item = await _status(session_factory, item_id)
    assert item.status == WorkItemStatus.REJECTED
    assert item.reason == RejectionReason.APPROVAL_UNVERIFIABLE
    assert route.call_count == intake_tasks.MAX_RETRIES + 1
    assert len(dispatcher.deliveries) == 1
    assert dispatcher.admits == 0


@respx.mock
async def test_task_recovers_when_aegis_comes_back_during_the_retries(
    seeded: str, session_factory: async_sessionmaker[AsyncSession], dispatcher: RecordingDispatcher
) -> None:
    route = respx.get(APPROVAL_URL).mock(
        side_effect=[httpx.ConnectError("down"), httpx.Response(502), _approval()]
    )
    item_id = await _new_item(session_factory)

    await _run_task(item_id)

    assert (await _status(session_factory, item_id)).status == WorkItemStatus.ACCEPTED
    assert route.call_count == 3


@respx.mock
async def test_task_rejects_an_approval_that_does_not_match(
    seeded: str, session_factory: async_sessionmaker[AsyncSession], dispatcher: RecordingDispatcher
) -> None:
    respx.get(APPROVAL_URL).mock(return_value=_approval(approver="mallory@example.com"))
    item_id = await _new_item(session_factory)

    await _run_task(item_id)

    item = await _status(session_factory, item_id)
    assert item.reason == RejectionReason.APPROVAL_NOT_RECORDED
    assert item.reason_detail == "the recorded approval differs in: approver"


@respx.mock
async def test_task_rejects_an_approval_given_for_another_change(
    seeded: str, session_factory: async_sessionmaker[AsyncSession], dispatcher: RecordingDispatcher
) -> None:
    respx.get(APPROVAL_URL).mock(
        return_value=_approval(
            acceptance_check_sha256=acceptance_check_digest("a different set of instructions")
        )
    )
    item_id = await _new_item(session_factory)

    await _run_task(item_id)

    item = await _status(session_factory, item_id)
    assert item.status == WorkItemStatus.REJECTED.value
    assert item.reason == RejectionReason.APPROVAL_MISMATCH
    assert (
        item.reason_detail == "the approval was given for a different change; it differs in: acceptance_check"
    )


@respx.mock
async def test_task_for_a_missing_item_does_nothing(dispatcher: RecordingDispatcher, seeded: str) -> None:
    await _run_task(uuid.uuid4())

    assert dispatcher.deliveries == []


async def test_client_without_an_adapter_ends_as_unverifiable(
    session_factory: async_sessionmaker[AsyncSession],
    db_session: AsyncSession,
    aegis_jwks_url: str,
    dispatcher: RecordingDispatcher,
) -> None:
    await clients_repo.add(
        db_session, client_id="other", name="Other", webhook_url="https://o.test/h", jwks_url=aegis_jwks_url
    )
    await clients_repo.add_repository(
        db_session, client_id="other", owner="acme", name="shop", default_base_branch="main"
    )
    await db_session.commit()
    async with session_factory() as session:
        result = await submit(
            session,
            client_id="other",
            idempotency_key="k1",
            request=WorkItemRequest.model_validate(valid_request()),
        )
        await session.commit()

    await _run_task(result.item.id)

    item = await _status(session_factory, result.item.id)
    assert item.reason == RejectionReason.APPROVAL_UNVERIFIABLE
