from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import EventType
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.main import create_app
from aegis_sdlc.models.tables import RequestNonce, Screenshot, WorkItem
from aegis_sdlc.repositories import clients as clients_repo
from aegis_sdlc.security.jws import make_token
from aegis_sdlc.security.keys import LocalKeySigner
from aegis_sdlc.services import outbox
from aegis_sdlc.services.intake import run_checks
from aegis_sdlc.tasks.schedule import purge_expired_nonces
from tests.support import FakeAdapter, RecordingDispatcher, auth_headers, to_bytes, valid_request

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("verified_step_log")]


@pytest.fixture
def dispatcher() -> RecordingDispatcher:
    return RecordingDispatcher()


@pytest.fixture
async def app(settings: Settings, dispatcher: RecordingDispatcher, seeded: str) -> AsyncIterator[FastAPI]:
    application = create_app(settings, dispatcher)
    yield application
    await application.state.engine.dispose()


@pytest.fixture
async def http(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def _post(
    http: httpx.AsyncClient,
    signer: LocalKeySigner,
    payload: dict[str, JsonValue] | None = None,
    *,
    key: str | None = "key-1",
) -> httpx.Response:
    body = to_bytes(payload or valid_request())
    return await http.post(
        "/v1/work-items", content=body, headers=auth_headers(signer, body, idempotency_key=key)
    )


async def _get(http: httpx.AsyncClient, signer: LocalKeySigner, path: str) -> httpx.Response:
    return await http.get(path, headers=auth_headers(signer, b""))


async def test_signed_request_is_stored_and_intake_is_enqueued(
    http: httpx.AsyncClient, aegis_signer: LocalKeySigner, dispatcher: RecordingDispatcher
) -> None:
    response = await _post(http, aegis_signer)

    assert response.status_code == 202
    body = response.json()
    assert body["success"] is True
    data = body["data"]
    assert data["status"] == "RECEIVED"
    assert data["round"] == 0
    assert data["repository"] == "acme/shop"
    assert data["reason"] is None
    assert dispatcher.intake_checks == [uuid.UUID(data["id"])]


async def test_work_item_can_be_read_back(http: httpx.AsyncClient, aegis_signer: LocalKeySigner) -> None:
    created = (await _post(http, aegis_signer)).json()["data"]

    response = await _get(http, aegis_signer, f"/v1/work-items/{created['id']}")

    assert response.status_code == 200
    assert response.json()["data"] == created


async def test_other_clients_items_look_like_missing_ones(
    http: httpx.AsyncClient,
    aegis_signer: LocalKeySigner,
    db_session: AsyncSession,
    aegis_jwks_url: str,
) -> None:
    created = (await _post(http, aegis_signer)).json()["data"]
    await clients_repo.add(
        db_session,
        client_id="other",
        name="Other",
        webhook_url="https://other.test/h",
        jwks_url=aegis_jwks_url,
    )
    await db_session.commit()

    # the same key pair stands in for the other client: only `iss` differs
    body = b""
    token, _ = make_token(aegis_signer, iss="other", aud="aegis-sdlc", body=body)
    response = await http.get(f"/v1/work-items/{created['id']}", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"
    assert created["id"] not in response.json()["error"]["message"]
    unknown = await _get(http, aegis_signer, f"/v1/work-items/{uuid.uuid4()}")
    assert unknown.json() == response.json()


async def test_replayed_token_is_refused(http: httpx.AsyncClient, aegis_signer: LocalKeySigner) -> None:
    body = to_bytes(valid_request())
    headers = auth_headers(aegis_signer, body, idempotency_key="key-1")

    first = await http.post("/v1/work-items", content=body, headers=headers)
    second = await http.post("/v1/work-items", content=body, headers=headers)

    assert first.status_code == 202
    assert second.status_code == 401
    assert second.json()["error"]["code"] == "replayed"


async def test_failed_request_still_uses_up_its_token(
    http: httpx.AsyncClient, aegis_signer: LocalKeySigner
) -> None:
    body = to_bytes(valid_request())
    headers = auth_headers(aegis_signer, body)  # no Idempotency-Key: the call fails with 400

    first = await http.post("/v1/work-items", content=body, headers=headers)
    second = await http.post("/v1/work-items", content=body, headers=headers)

    assert first.status_code == 400
    assert second.json()["error"]["code"] == "replayed"


async def test_body_changed_after_signing_is_refused(
    http: httpx.AsyncClient, aegis_signer: LocalKeySigner
) -> None:
    signed = to_bytes(valid_request())
    tampered = to_bytes(valid_request(acceptance_check="something else entirely"))

    response = await http.post(
        "/v1/work-items",
        content=tampered,
        headers=auth_headers(aegis_signer, signed, idempotency_key="key-1"),
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "body_mismatch"


async def test_unknown_client_is_refused(http: httpx.AsyncClient, aegis_signer: LocalKeySigner) -> None:
    body = to_bytes(valid_request())

    response = await http.post(
        "/v1/work-items",
        content=body,
        headers=auth_headers(aegis_signer, body, iss="mallory", idempotency_key="k"),
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unknown_client"


async def test_disabled_client_is_refused(
    http: httpx.AsyncClient, aegis_signer: LocalKeySigner, db_session: AsyncSession
) -> None:
    await db_session.execute(sa.text("UPDATE clients SET enabled = false"))
    await db_session.commit()

    response = await _post(http, aegis_signer)

    assert response.json()["error"]["code"] == "unknown_client"


@pytest.mark.parametrize("header", [None, "Basic abc", "Bearer ", "Bearer not-a-jwt"])
async def test_missing_or_malformed_authorization_is_refused(
    http: httpx.AsyncClient, header: str | None
) -> None:
    headers = {} if header is None else {"Authorization": header}

    response = await http.get("/v1/events", headers=headers)

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "malformed"


async def test_wrong_audience_and_expired_tokens_are_refused(
    http: httpx.AsyncClient, aegis_signer: LocalKeySigner
) -> None:
    wrong_aud = await http.get("/v1/events", headers=auth_headers(aegis_signer, b"", aud="somebody-else"))
    token, _ = make_token(
        aegis_signer, iss="aegis", aud="aegis-sdlc", body=b"", now=datetime.now(UTC).timestamp() - 600
    )
    expired = await http.get("/v1/events", headers={"Authorization": f"Bearer {token}"})

    assert wrong_aud.json()["error"]["code"] == "wrong_audience"
    assert expired.json()["error"]["code"] == "expired"


async def test_unreachable_key_set_is_a_401_that_says_nothing_about_the_key(
    http: httpx.AsyncClient, aegis_signer: LocalKeySigner, db_session: AsyncSession
) -> None:
    await db_session.execute(sa.text("UPDATE clients SET jwks_url = 'file:///nonexistent/jwks.json'"))
    await db_session.commit()

    response = await http.get("/v1/events", headers=auth_headers(aegis_signer, b""))

    assert response.status_code == 401
    assert response.json()["error"] == {
        "code": "jwks_unavailable",
        "message": "Authentication failed",
        "details": {},
    }


async def test_nonce_is_kept_until_after_the_token_expires(
    http: httpx.AsyncClient, aegis_signer: LocalKeySigner, db_session: AsyncSession, settings: Settings
) -> None:
    await _get(http, aegis_signer, "/v1/events")

    expires_at = await db_session.scalar(sa.select(RequestNonce.expires_at))
    assert expires_at is not None
    remaining = (expires_at - datetime.now(UTC)).total_seconds()
    assert 60 < remaining <= 60 + settings.clock_skew_seconds + 1


@pytest.mark.parametrize("key", [None, "", "has space", "x" * 129, "semi;colon"])
async def test_idempotency_key_is_required_and_checked(
    http: httpx.AsyncClient, aegis_signer: LocalKeySigner, key: str | None
) -> None:
    response = await _post(http, aegis_signer, key=key)

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "idempotency_key_required"


async def test_same_key_and_body_gives_one_item_and_a_200(
    http: httpx.AsyncClient,
    aegis_signer: LocalKeySigner,
    dispatcher: RecordingDispatcher,
    db_session: AsyncSession,
) -> None:
    first = await _post(http, aegis_signer)
    second = await _post(http, aegis_signer)

    assert (first.status_code, second.status_code) == (202, 200)
    assert second.json()["data"] == first.json()["data"]
    assert await db_session.scalar(sa.text("SELECT count(*) FROM work_items")) == 1
    assert len(dispatcher.intake_checks) == 1


async def test_same_key_with_another_body_is_a_conflict(
    http: httpx.AsyncClient, aegis_signer: LocalKeySigner
) -> None:
    await _post(http, aegis_signer)

    response = await _post(http, aegis_signer, valid_request(plan_id="PLAN-2"))

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "idempotency_conflict"


async def test_key_order_in_the_body_does_not_change_the_request(
    http: httpx.AsyncClient, aegis_signer: LocalKeySigner
) -> None:
    payload = valid_request()
    await _post(http, aegis_signer, payload)

    reordered = dict(reversed(list(payload.items())))
    response = await _post(http, aegis_signer, reordered)

    assert response.status_code == 200


async def test_two_requests_racing_on_one_key_make_one_item(
    http: httpx.AsyncClient, aegis_signer: LocalKeySigner, db_session: AsyncSession
) -> None:
    responses = await asyncio.gather(*(_post(http, aegis_signer) for _ in range(4)))

    assert sorted(r.status_code for r in responses) == [200, 200, 200, 202]
    assert await db_session.scalar(sa.text("SELECT count(*) FROM work_items")) == 1


@pytest.mark.parametrize(
    "overrides",
    [
        {"extra": "field"},
        {"incident_id": "has space"},
        {"incident_id": ""},
        {"acceptance_check": "x" * 4001},
        {"base_branch": "../main"},
        {"base_branch": "-main"},
        {"repository": {"host": "sourceforge", "owner": "acme", "name": "shop"}},
        {"repository": {"host": "github", "owner": "acme/evil", "name": "shop"}},
    ],
)
async def test_invalid_bodies_are_422_in_the_envelope(
    http: httpx.AsyncClient, aegis_signer: LocalKeySigner, overrides: dict[str, JsonValue]
) -> None:
    response = await _post(http, aegis_signer, valid_request(**overrides))

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


async def test_events_are_listed_per_item_and_per_client_in_order(
    http: httpx.AsyncClient,
    aegis_signer: LocalKeySigner,
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
) -> None:
    first = (await _post(http, aegis_signer, key="k1")).json()["data"]["id"]
    second = (
        await _post(http, aegis_signer, valid_request(plan_id="P2", approval_id="APPR-2"), key="k2")
    ).json()["data"]["id"]
    for item_id in (first, second):
        await run_checks(
            session_factory, work_item_id=uuid.UUID(item_id), adapter=FakeAdapter(), settings=settings
        )
    async with session_factory() as session, session.begin():
        item = await session.get(WorkItem, uuid.UUID(first))
        assert item is not None
        await outbox.emit(session, item, EventType.NEEDS_INFO, {"question": "which build?"})

    per_item = (await _get(http, aegis_signer, f"/v1/work-items/{first}/events")).json()["data"]
    stream = (await _get(http, aegis_signer, "/v1/events")).json()["data"]

    assert [e["type"] for e in per_item] == ["accepted", "needs_info"]
    assert [e["work_item_id"] for e in stream] == [first, second, first]
    assert [e["event_id"] for e in stream] == sorted(e["event_id"] for e in stream)
    assert per_item[1]["data"] == {"question": "which build?"}

    page = (await _get(http, aegis_signer, "/v1/events?limit=2")).json()["data"]
    rest = (await _get(http, aegis_signer, f"/v1/events?after={page[-1]['event_id']}&limit=2")).json()["data"]
    assert [e["event_id"] for e in page + rest] == [e["event_id"] for e in stream]


@pytest.mark.parametrize("query", ["limit=0", "limit=201", "after=not-a-ulid", "after=" + "i" * 26])
async def test_event_query_is_validated(
    http: httpx.AsyncClient, aegis_signer: LocalKeySigner, query: str
) -> None:
    response = await _get(http, aegis_signer, f"/v1/events?{query}")

    assert response.status_code == 422


async def test_events_of_an_unknown_item_are_404(
    http: httpx.AsyncClient, aegis_signer: LocalKeySigner
) -> None:
    response = await _get(http, aegis_signer, f"/v1/work-items/{uuid.uuid4()}/events")

    assert response.status_code == 404


async def test_nonces_older_than_their_token_are_purged(
    db_session: AsyncSession, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    now = datetime.now(UTC)
    for jti, expires in (("old", now - timedelta(minutes=1)), ("fresh", now + timedelta(minutes=1))):
        db_session.add(RequestNonce(jti=jti, client_id="aegis", expires_at=expires))
    await db_session.commit()

    assert await purge_expired_nonces(session_factory) == 1

    remaining = (await db_session.scalars(sa.select(RequestNonce.jti))).all()
    assert list(remaining) == ["fresh"]


async def test_screenshots_are_listed_and_each_png_is_served(
    http: httpx.AsyncClient, aegis_signer: LocalKeySigner, db_session: AsyncSession
) -> None:
    created = (await _post(http, aegis_signer)).json()["data"]
    item_id = uuid.UUID(created["id"])
    png = b"\x89PNG\r\n\x1a\n" + b"fake"
    shot = Screenshot(
        work_item_id=item_id,
        side="work",
        ordinal=0,
        page_path="/",
        page_status=200,
        title="Shop",
        png=png,
        sha256="ab12",
    )
    missing = Screenshot(
        work_item_id=item_id, side="work", ordinal=1, page_path="/orders", error="Timeout 30000ms exceeded"
    )
    db_session.add_all([shot, missing])
    await db_session.commit()

    listed = await _get(http, aegis_signer, f"/v1/work-items/{item_id}/screenshots")

    assert listed.status_code == 200
    first, second = listed.json()["data"]
    assert (first["page_path"], first["page_status"], first["title"], first["has_image"]) == (
        "/",
        200,
        "Shop",
        True,
    )
    assert (second["page_path"], second["has_image"], second["error"]) == (
        "/orders",
        False,
        "Timeout 30000ms exceeded",
    )
    image = await _get(http, aegis_signer, f"/v1/work-items/{item_id}/screenshots/{first['id']}")
    assert image.status_code == 200
    assert image.headers["content-type"] == "image/png" and image.content == png
    none = await _get(http, aegis_signer, f"/v1/work-items/{item_id}/screenshots/{second['id']}")
    assert none.status_code == 404 and none.json()["error"]["code"] == "not_found"
    unknown = await _get(http, aegis_signer, f"/v1/work-items/{uuid.uuid4()}/screenshots")
    assert unknown.status_code == 404


async def test_another_clients_screenshots_look_missing(
    http: httpx.AsyncClient, aegis_signer: LocalKeySigner, db_session: AsyncSession, aegis_jwks_url: str
) -> None:
    created = (await _post(http, aegis_signer)).json()["data"]
    shot = Screenshot(
        work_item_id=uuid.UUID(created["id"]),
        side="base",
        ordinal=0,
        page_path="/",
        png=b"\x89PNG",
        sha256="x",
    )
    db_session.add(shot)
    await clients_repo.add(
        db_session,
        client_id="other",
        name="Other",
        webhook_url="https://other.test/h",
        jwks_url=aegis_jwks_url,
    )
    await db_session.commit()

    token, _ = make_token(aegis_signer, iss="other", aud="aegis-sdlc", body=b"")
    headers = {"Authorization": f"Bearer {token}"}
    response = await http.get(f"/v1/work-items/{created['id']}/screenshots/{shot.id}", headers=headers)

    assert response.status_code == 404


async def test_an_approval_starts_only_one_work_item(
    http: httpx.AsyncClient, aegis_signer: LocalKeySigner, db_session: AsyncSession
) -> None:
    first = await _post(http, aegis_signer, valid_request(), key="key-1")
    # another key, same approval, other instructions: the attack of one approval reused
    again = await _post(http, aegis_signer, valid_request(acceptance_check="something else"), key="key-2")
    other = await _post(http, aegis_signer, valid_request(approval_id="APPR-2"), key="key-3")

    assert first.status_code == 202
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "approval_already_used"
    assert other.status_code == 202
    assert await db_session.scalar(sa.text("SELECT count(*) FROM work_items")) == 2
    # the exact retry of the first request still answers with the original item
    retry = await _post(http, aegis_signer, valid_request(), key="key-1")
    assert retry.status_code == 200
    assert retry.json()["data"] == first.json()["data"]


async def test_two_requests_racing_on_one_approval_make_one_item(
    http: httpx.AsyncClient, aegis_signer: LocalKeySigner, db_session: AsyncSession
) -> None:
    responses = await asyncio.gather(*(_post(http, aegis_signer, key=f"key-{n}") for n in range(4)))

    assert sorted(r.status_code for r in responses) == [202, 409, 409, 409]
    assert await db_session.scalar(sa.text("SELECT count(*) FROM work_items")) == 1


async def test_another_clients_approval_ids_are_its_own(
    http: httpx.AsyncClient,
    aegis_signer: LocalKeySigner,
    db_session: AsyncSession,
    aegis_jwks_url: str,
) -> None:
    await clients_repo.add(
        db_session,
        client_id="other",
        name="Other",
        webhook_url="https://other.test/h",
        jwks_url=aegis_jwks_url,
    )
    await clients_repo.add_repository(
        db_session, client_id="other", owner="acme", name="shop", default_base_branch="main"
    )
    await db_session.commit()
    await _post(http, aegis_signer)

    body = to_bytes(valid_request())
    response = await http.post(
        "/v1/work-items",
        content=body,
        headers=auth_headers(aegis_signer, body, iss="other", idempotency_key="key-1"),
    )

    assert response.status_code == 202
