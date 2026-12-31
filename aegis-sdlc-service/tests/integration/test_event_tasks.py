"""The beat and delivery tasks, run eagerly against the real database."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.core.config import get_settings
from aegis_sdlc.core.domain import EventType
from aegis_sdlc.models.tables import RequestNonce, WorkItem, WorkItemEvent
from aegis_sdlc.schemas.work_items import WorkItemRequest
from aegis_sdlc.services import outbox
from aegis_sdlc.services.intake import submit
from aegis_sdlc.tasks import events as event_tasks
from aegis_sdlc.tasks import schedule as schedule_tasks
from tests.support import CLIENT_ID, WEBHOOK_URL, valid_request

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("verified_step_log")]


@pytest.fixture(autouse=True)
def task_environment(monkeypatch: pytest.MonkeyPatch, signing_key_file: Path) -> None:
    monkeypatch.setenv("SDLC_SIGNING_KEY_FILE", str(signing_key_file))
    get_settings.cache_clear()


async def _emit_event(factory: async_sessionmaker[AsyncSession]) -> str:
    async with factory() as session, session.begin():
        result = await submit(
            session,
            client_id=CLIENT_ID,
            idempotency_key=str(uuid.uuid4()),
            request=WorkItemRequest.model_validate(valid_request()),
        )
        item: WorkItem = result.item
        return (await outbox.emit(session, item, EventType.ACCEPTED, {})).event_id


@respx.mock
async def test_deliver_task_posts_and_marks_the_event_delivered(
    seeded: str, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    webhook = respx.post(WEBHOOK_URL).mock(return_value=httpx.Response(200))
    event_id = await _emit_event(session_factory)

    result = await asyncio.to_thread(event_tasks.deliver_event.apply, args=(event_id,))

    assert result.get() == "delivered"
    assert webhook.call_count == 1
    async with session_factory() as session:
        event = await session.get(WorkItemEvent, event_id)
        assert event is not None
        assert event.delivered_at is not None


async def test_sweep_task_enqueues_due_events(
    seeded: str, session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    event_id = await _emit_event(session_factory)
    sent: list[str] = []
    monkeypatch.setattr(event_tasks.deliver_event, "delay", lambda arg: sent.append(arg))

    result = await asyncio.to_thread(event_tasks.sweep_events.apply)

    assert result.get() == 1
    assert sent == [event_id]


async def test_purge_task_deletes_only_expired_nonces(
    db_session: AsyncSession, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    now = datetime.now(UTC)
    db_session.add(RequestNonce(jti="old", client_id="aegis", expires_at=now - timedelta(hours=1)))
    db_session.add(RequestNonce(jti="fresh", client_id="aegis", expires_at=now + timedelta(hours=1)))
    await db_session.commit()

    result = await asyncio.to_thread(schedule_tasks.purge_nonces.apply)

    assert result.get() == 1
    assert list((await db_session.scalars(sa.select(RequestNonce.jti))).all()) == ["fresh"]
