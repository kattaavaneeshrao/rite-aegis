from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx
import sqlalchemy as sa
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import EventType
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.main import create_app
from aegis_sdlc.models.tables import WorkItem, WorkItemEvent
from aegis_sdlc.repositories import events as events_repo
from aegis_sdlc.schemas.events import EventEnvelope
from aegis_sdlc.schemas.work_items import WorkItemRequest
from aegis_sdlc.security.jws import TokenError, verify_token
from aegis_sdlc.security.keys import LocalKeySigner
from aegis_sdlc.services import outbox
from aegis_sdlc.services.delivery import (
    PARK_AFTER,
    PARK_AFTER_ATTEMPTS,
    DeliveryResult,
    backoff_seconds,
    deliver,
    next_in_line,
    sweep,
)
from aegis_sdlc.services.intake import run_checks, submit
from aegis_sdlc.services.step_log import canonical_json
from aegis_sdlc.services.usage import metrics_text
from tests.support import (
    CLIENT_ID,
    SERVICE_ID,
    WEBHOOK_URL,
    FakeAdapter,
    RecordingDispatcher,
    auth_headers,
    to_bytes,
    valid_request,
)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("verified_step_log")]


async def _new_item(factory: async_sessionmaker[AsyncSession], key: str = "k1") -> uuid.UUID:
    async with factory() as session:
        result = await submit(
            session,
            client_id=CLIENT_ID,
            idempotency_key=key,
            request=WorkItemRequest.model_validate(
                valid_request(approval_id=f"APPR-{key.removeprefix('k')}")
            ),
        )
        await session.commit()
        return result.item.id


async def _emit(
    factory: async_sessionmaker[AsyncSession], item_id: uuid.UUID, kind: EventType, data: dict[str, JsonValue]
) -> str:
    async with factory() as session, session.begin():
        item = await session.get(WorkItem, item_id)
        assert item is not None
        return (await outbox.emit(session, item, kind, data)).event_id


async def _event(factory: async_sessionmaker[AsyncSession], event_id: str) -> WorkItemEvent:
    async with factory() as session:
        row = await session.get(WorkItemEvent, event_id)
        assert row is not None
        return row


@respx.mock
async def test_signed_event_reaches_the_webhook_and_verifies_against_our_jwks(
    seeded: str,
    settings: Settings,
    signer: LocalKeySigner,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    webhook = respx.post(WEBHOOK_URL).mock(return_value=httpx.Response(204))
    item_id = await _new_item(session_factory)
    event_id = await run_checks(
        session_factory, work_item_id=item_id, adapter=FakeAdapter(), settings=settings
    )
    assert event_id is not None

    result = await deliver(session_factory, signer=signer, settings=settings, event_id=event_id)

    assert result == DeliveryResult.DELIVERED
    request = webhook.calls.last.request
    token = request.headers["authorization"].removeprefix("Bearer ")
    claims = verify_token(
        token,
        {"keys": [signer.public_jwk()]},
        expected_iss=SERVICE_ID,
        expected_aud=CLIENT_ID,
        body=request.content,
        max_lifetime=60,
        skew=30,
    )
    assert claims["jti"] == event_id
    envelope = EventEnvelope.model_validate_json(request.content)
    assert envelope.type == EventType.ACCEPTED
    assert envelope.work_item_id == str(item_id)
    assert request.content == canonical_json((await _event(session_factory, event_id)).payload).encode()
    assert (await _event(session_factory, event_id)).delivered_at is not None


@respx.mock
async def test_published_jwks_verifies_a_delivery_made_through_the_app(
    seeded: str,
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The key the webhook receiver would fetch from /.well-known/jwks.json is the one that signed."""
    webhook = respx.post(WEBHOOK_URL).mock(return_value=httpx.Response(200))
    dispatcher = RecordingDispatcher()
    app: FastAPI = create_app(settings, dispatcher)
    try:
        item_id = await _new_item(session_factory)
        event_id = await run_checks(
            session_factory, work_item_id=item_id, adapter=FakeAdapter(), settings=settings
        )
        assert event_id is not None
        await deliver(session_factory, signer=app.state.signer, settings=settings, event_id=event_id)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
            jwks = (await http.get("/.well-known/jwks.json")).json()
    finally:
        await app.state.engine.dispose()

    request = webhook.calls.last.request
    claims = verify_token(
        request.headers["authorization"].removeprefix("Bearer "),
        jwks,
        expected_iss=SERVICE_ID,
        expected_aud=CLIENT_ID,
        body=request.content,
        max_lifetime=60,
        skew=30,
    )
    assert claims["jti"] == event_id


@respx.mock
async def test_token_is_bound_to_the_body(
    seeded: str,
    settings: Settings,
    signer: LocalKeySigner,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    webhook = respx.post(WEBHOOK_URL).mock(return_value=httpx.Response(200))
    item_id = await _new_item(session_factory)
    event_id = await _emit(session_factory, item_id, EventType.ACCEPTED, {})

    await deliver(session_factory, signer=signer, settings=settings, event_id=event_id)

    request = webhook.calls.last.request
    with pytest.raises(TokenError) as raised:
        verify_token(
            request.headers["authorization"].removeprefix("Bearer "),
            {"keys": [signer.public_jwk()]},
            expected_iss=SERVICE_ID,
            expected_aud=CLIENT_ID,
            body=request.content + b" ",
            max_lifetime=60,
            skew=30,
        )
    assert raised.value.code == "body_mismatch"


@respx.mock
async def test_failures_are_recorded_with_backoff_and_delivered_later_by_the_sweep(
    seeded: str,
    settings: Settings,
    signer: LocalKeySigner,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    webhook = respx.post(WEBHOOK_URL).mock(return_value=httpx.Response(503, text="secret internals"))
    item_id = await _new_item(session_factory)
    event_id = await _emit(session_factory, item_id, EventType.ACCEPTED, {})
    start = datetime.now(UTC)

    first = await deliver(session_factory, signer=signer, settings=settings, event_id=event_id, now=start)
    event = await _event(session_factory, event_id)
    assert first == DeliveryResult.FAILED
    assert (event.attempts, event.last_error, event.delivered_at) == (1, "HTTP 503", None)
    assert event.next_attempt_at == start + timedelta(seconds=60)
    assert "secret" not in (event.last_error or "")

    # not due yet: neither the sweep nor a direct call tries again
    assert await sweep(session_factory, now=start + timedelta(seconds=30)) == []
    assert (
        await deliver(session_factory, signer=signer, settings=settings, event_id=event_id, now=start)
        == DeliveryResult.SKIPPED
    )
    assert webhook.call_count == 1

    second = await deliver(
        session_factory,
        signer=signer,
        settings=settings,
        event_id=event_id,
        now=start + timedelta(seconds=61),
    )
    assert second == DeliveryResult.FAILED
    assert (await _event(session_factory, event_id)).attempts == 2

    # the webhook recovers; the sweep finds the event once its backoff has passed
    webhook.mock(return_value=httpx.Response(200))
    later = start + timedelta(minutes=10)
    assert await sweep(session_factory, now=later) == [event_id]
    third = await deliver(session_factory, signer=signer, settings=settings, event_id=event_id, now=later)
    assert third == DeliveryResult.DELIVERED
    assert await sweep(session_factory, now=later + timedelta(hours=2)) == []


@respx.mock
async def test_network_error_is_recorded_by_class_name(
    seeded: str,
    settings: Settings,
    signer: LocalKeySigner,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    respx.post(WEBHOOK_URL).mock(side_effect=httpx.ConnectError("boom: secret host"))
    event_id = await _emit(session_factory, await _new_item(session_factory), EventType.ACCEPTED, {})

    result = await deliver(session_factory, signer=signer, settings=settings, event_id=event_id)

    assert result == DeliveryResult.FAILED
    assert (await _event(session_factory, event_id)).last_error == "ConnectError"


@respx.mock
async def test_a_later_event_waits_for_the_earlier_one(
    seeded: str,
    settings: Settings,
    signer: LocalKeySigner,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    webhook = respx.post(WEBHOOK_URL).mock(return_value=httpx.Response(500))
    item_id = await _new_item(session_factory)
    earlier = await _emit(session_factory, item_id, EventType.ACCEPTED, {})
    later = await _emit(session_factory, item_id, EventType.NEEDS_INFO, {"question": "q"})
    start = datetime.now(UTC)

    await deliver(session_factory, signer=signer, settings=settings, event_id=earlier, now=start)
    blocked = await deliver(session_factory, signer=signer, settings=settings, event_id=later, now=start)
    assert blocked == DeliveryResult.WAITING
    assert webhook.call_count == 1
    assert (await _event(session_factory, later)).attempts == 0
    # the sweep only ever offers the head of each work item's queue
    assert await sweep(session_factory, now=start + timedelta(hours=1)) == [earlier]

    webhook.mock(return_value=httpx.Response(200))
    now = start + timedelta(hours=1)
    assert await deliver(session_factory, signer=signer, settings=settings, event_id=earlier, now=now) == (
        DeliveryResult.DELIVERED
    )
    assert await sweep(session_factory, now=now) == [later]
    assert await deliver(session_factory, signer=signer, settings=settings, event_id=later, now=now) == (
        DeliveryResult.DELIVERED
    )
    sent = [call.request.content for call in webhook.calls][-2:]
    assert [EventEnvelope.model_validate_json(body).event_id for body in sent] == [earlier, later]


@respx.mock
async def test_other_work_items_are_not_held_back(
    seeded: str,
    settings: Settings,
    signer: LocalKeySigner,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    respx.post(WEBHOOK_URL).mock(return_value=httpx.Response(200))
    blocked_item = await _new_item(session_factory, "k1")
    free_item = await _new_item(session_factory, "k2")
    await _emit(session_factory, blocked_item, EventType.ACCEPTED, {})
    free = await _emit(session_factory, free_item, EventType.ACCEPTED, {})

    assert (
        await deliver(session_factory, signer=signer, settings=settings, event_id=free)
        == DeliveryResult.DELIVERED
    )


@respx.mock
async def test_delivered_and_unknown_events_are_skipped(
    seeded: str,
    settings: Settings,
    signer: LocalKeySigner,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    webhook = respx.post(WEBHOOK_URL).mock(return_value=httpx.Response(200))
    event_id = await _emit(session_factory, await _new_item(session_factory), EventType.ACCEPTED, {})

    await deliver(session_factory, signer=signer, settings=settings, event_id=event_id)
    again = await deliver(session_factory, signer=signer, settings=settings, event_id=event_id)
    unknown = await deliver(session_factory, signer=signer, settings=settings, event_id="0" * 26)

    assert (again, unknown) == (DeliveryResult.SKIPPED, DeliveryResult.SKIPPED)
    assert webhook.call_count == 1


async def test_two_deliverers_do_not_send_the_same_event_twice(
    seeded: str,
    settings: Settings,
    signer: LocalKeySigner,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    with respx.mock:
        route = respx.post(WEBHOOK_URL)
        entered, release = asyncio.Event(), asyncio.Event()

        async def slow(request: httpx.Request) -> httpx.Response:
            entered.set()
            await release.wait()
            return httpx.Response(200)

        route.mock(side_effect=slow)
        event_id = await _emit(session_factory, await _new_item(session_factory), EventType.ACCEPTED, {})

        # the first deliverer is held inside its send; the second finds the event taken
        first = asyncio.create_task(
            deliver(session_factory, signer=signer, settings=settings, event_id=event_id)
        )
        await asyncio.wait_for(entered.wait(), timeout=60)
        second = await asyncio.wait_for(
            deliver(session_factory, signer=signer, settings=settings, event_id=event_id), timeout=60
        )
        release.set()
        results = [await first, second]

    assert sorted(results) == [DeliveryResult.DELIVERED, DeliveryResult.SKIPPED]
    assert route.call_count == 1


def test_backoff_doubles_from_thirty_seconds_and_stops_at_an_hour() -> None:
    assert [backoff_seconds(n) for n in (1, 2, 3, 4, 7, 8, 50)] == [60, 120, 240, 480, 3600, 3600, 3600]


async def test_sweep_offers_at_most_one_hundred_events(
    seeded: str, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    async with session_factory() as session:
        for n in range(101):
            result = await submit(
                session,
                client_id=CLIENT_ID,
                idempotency_key=f"bulk-{n}",
                request=WorkItemRequest.model_validate(valid_request(approval_id=f"APPR-bulk-{n}")),
            )
            await outbox.emit(session, result.item, EventType.ACCEPTED, {})
        await session.commit()

    assert len(await sweep(session_factory)) == 100


@respx.mock
async def test_whole_flow_from_signed_request_to_signed_event(
    seeded: str,
    settings: Settings,
    aegis_signer: LocalKeySigner,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    webhook = respx.post(WEBHOOK_URL).mock(return_value=httpx.Response(200))
    dispatcher = RecordingDispatcher()
    app = create_app(settings, dispatcher)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
            body = to_bytes(valid_request())
            response = await http.post(
                "/v1/work-items",
                content=body,
                headers=auth_headers(aegis_signer, body, idempotency_key="flow-1"),
            )
            assert response.status_code == 202
            assert response.json()["data"]["status"] == "RECEIVED"

            (item_id,) = dispatcher.intake_checks
            event_id = await run_checks(
                session_factory, work_item_id=item_id, adapter=FakeAdapter(), settings=settings
            )
            assert event_id is not None
            await deliver(session_factory, signer=app.state.signer, settings=settings, event_id=event_id)
            jwks = (await http.get("/.well-known/jwks.json")).json()
            status = await http.get(f"/v1/work-items/{item_id}", headers=auth_headers(aegis_signer, b""))
    finally:
        await app.state.engine.dispose()

    assert status.json()["data"]["status"] == "ACCEPTED"
    request = webhook.calls.last.request
    verify_token(
        request.headers["authorization"].removeprefix("Bearer "),
        jwks,
        expected_iss=SERVICE_ID,
        expected_aud=CLIENT_ID,
        body=request.content,
        max_lifetime=60,
        skew=30,
    )
    assert EventEnvelope.model_validate_json(request.content).type == EventType.ACCEPTED


async def test_every_status_change_has_a_step_log_entry(
    seeded: str,
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    db_session: AsyncSession,
) -> None:
    accepted = await _new_item(session_factory, "k1")
    rejected = await _new_item(session_factory, "k2")
    await run_checks(session_factory, work_item_id=accepted, adapter=FakeAdapter(), settings=settings)
    await run_checks(
        session_factory, work_item_id=rejected, adapter=FakeAdapter(recorded=False), settings=settings
    )

    rows = (
        await db_session.execute(sa.text("SELECT work_item_id, decision FROM step_log ORDER BY id"))
    ).all()

    by_item: dict[uuid.UUID, list[str]] = {}
    for row in rows:
        by_item.setdefault(row.work_item_id, []).append(row.decision)
    assert by_item == {
        accepted: ["received", "accepted"],
        rejected: ["received", "rejected: approval_not_recorded"],
    }


@respx.mock
async def test_after_a_delivery_the_next_event_of_the_same_item_is_next_in_line(
    seeded: str,
    settings: Settings,
    signer: LocalKeySigner,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    # seen live: dozens of step events, each left WAITING, then one per sweep (30 s): the failed event came 25 min late
    respx.post(WEBHOOK_URL).mock(return_value=httpx.Response(200))
    item_id = await _new_item(session_factory, "k1")
    other_item = await _new_item(session_factory, "k2")
    first = await _emit(session_factory, item_id, EventType.ACCEPTED, {})
    other = await _emit(session_factory, other_item, EventType.ACCEPTED, {})
    second = await _emit(session_factory, item_id, EventType.NEEDS_INFO, {"question": "q"})
    start = datetime.now(UTC)

    assert await deliver(session_factory, signer=signer, settings=settings, event_id=first, now=start) == (
        DeliveryResult.DELIVERED
    )
    # the same item's next event, never another item's
    assert await next_in_line(session_factory, first, now=start) == second
    assert await deliver(session_factory, signer=signer, settings=settings, event_id=second, now=start) == (
        DeliveryResult.DELIVERED
    )
    assert await next_in_line(session_factory, second, now=start) is None
    assert other != second


@respx.mock
async def test_an_event_that_is_not_due_yet_is_not_next_in_line(
    seeded: str,
    settings: Settings,
    signer: LocalKeySigner,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    respx.post(WEBHOOK_URL).mock(return_value=httpx.Response(200))
    item_id = await _new_item(session_factory)
    first = await _emit(session_factory, item_id, EventType.ACCEPTED, {})
    await _emit(session_factory, item_id, EventType.NEEDS_INFO, {"question": "q"})
    long_ago = datetime(2000, 1, 1, tzinfo=UTC)
    # the sweep's backoff decides when a failed event is due; handing on must not skip it
    assert await next_in_line(session_factory, first, now=long_ago) is None


async def _set(factory: async_sessionmaker[AsyncSession], event_id: str, **values: object) -> None:
    async with factory() as session, session.begin():
        await session.execute(
            sa.update(WorkItemEvent).where(WorkItemEvent.event_id == event_id).values(**values)
        )


@respx.mock
async def test_a_work_items_events_are_parked_after_fifty_failed_attempts_and_replayed_in_order(
    seeded: str,
    settings: Settings,
    signer: LocalKeySigner,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    webhook = respx.post(WEBHOOK_URL).mock(return_value=httpx.Response(500))
    stuck = await _new_item(session_factory, "k1")
    other = await _new_item(session_factory, "k2")
    first = await _emit(session_factory, stuck, EventType.ACCEPTED, {})
    second = await _emit(session_factory, stuck, EventType.NEEDS_INFO, {"question": "q"})
    elsewhere = await _emit(session_factory, other, EventType.ACCEPTED, {})
    now = datetime.now(UTC)
    await _set(session_factory, first, attempts=PARK_AFTER_ATTEMPTS - 1)

    result = await deliver(session_factory, signer=signer, settings=settings, event_id=first, now=now)

    assert result == DeliveryResult.PARKED
    assert (await _event(session_factory, first)).parked_at == now
    assert (await _event(session_factory, second)).parked_at == now
    # the sweep leaves the parked item alone; another work item's events still go
    later = now + timedelta(days=1)
    assert await sweep(session_factory, now=later) == [elsewhere]
    assert await deliver(session_factory, signer=signer, settings=settings, event_id=first, now=later) == (
        DeliveryResult.SKIPPED
    )
    async with session_factory() as session:
        parked = await events_repo.parked_items(session)
        text = await metrics_text(session)
    assert [(p.work_item_id, p.events, p.attempts) for p in parked] == [(stuck, 2, PARK_AFTER_ATTEMPTS)]
    assert "sdlc_events_parked 2" in text and "sdlc_events_undelivered 1" in text

    # an operator replays once the client is back: fresh attempts, delivered in order
    webhook.mock(return_value=httpx.Response(200))
    async with session_factory() as session, session.begin():
        assert await events_repo.replay_item(session, stuck, later) == 2
    assert first in await sweep(session_factory, now=later)
    assert (await _event(session_factory, first)).attempts == 0
    assert await deliver(session_factory, signer=signer, settings=settings, event_id=first, now=later) == (
        DeliveryResult.DELIVERED
    )
    assert await next_in_line(session_factory, first, now=later) == second


@respx.mock
async def test_an_event_failing_for_three_days_parks_its_work_item(
    seeded: str,
    settings: Settings,
    signer: LocalKeySigner,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    respx.post(WEBHOOK_URL).mock(return_value=httpx.Response(503))
    event_id = await _emit(session_factory, await _new_item(session_factory), EventType.ACCEPTED, {})
    now = datetime.now(UTC)
    await _set(session_factory, event_id, occurred_at=now - PARK_AFTER - timedelta(minutes=1), attempts=3)

    result = await deliver(session_factory, signer=signer, settings=settings, event_id=event_id, now=now)

    assert result == DeliveryResult.PARKED
    assert (await _event(session_factory, event_id)).last_error == "HTTP 503"
