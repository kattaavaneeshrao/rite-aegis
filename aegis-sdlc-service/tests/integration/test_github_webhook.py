"""The GitHub webhook receiver (story 08b): every refusal path, dedupe, and what a delivery may start."""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from collections.abc import AsyncIterator
from typing import cast

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr

from aegis_sdlc.core.config import Settings
from aegis_sdlc.main import create_app
from aegis_sdlc.tasks.dispatch import TaskDispatcher

pytestmark = pytest.mark.integration

SECRET = "w" * 32
SHA = "c" * 40


def _delivery() -> str:
    # github_deliveries is not emptied between tests (shared conftest), so every test uses its own ids
    return f"d-{uuid.uuid4()}"


class Recorder:
    def __init__(self) -> None:
        self.github: list[tuple[str, str]] = []

    def enqueue_github_event(self, delivery_id: str, event: str, payload_json: str) -> None:
        self.github.append((delivery_id, event))


@pytest.fixture
def recorder() -> Recorder:
    return Recorder()


@pytest.fixture
async def client(settings: Settings, seeded: str, recorder: Recorder) -> AsyncIterator[httpx.AsyncClient]:
    configured = settings.model_copy(update={"github_app_id": 1, "github_webhook_secret": SecretStr(SECRET)})
    app: FastAPI = create_app(configured, cast(TaskDispatcher, recorder))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        yield http
    await app.state.engine.dispose()


def _sign(body: bytes, secret: str = SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _check_run(repo: str = "acme/shop", sha: str = SHA, installation: int | None = None) -> bytes:
    payload: dict[str, object] = {
        "action": "completed",
        "check_run": {"head_sha": sha},
        "repository": {"full_name": repo},
    }
    if installation is not None:
        payload["installation"] = {"id": installation}
    return json.dumps(payload).encode()


async def _post(
    client: httpx.AsyncClient,
    body: bytes,
    *,
    event: str | None = "check_run",
    delivery: str | None = "auto",
    signature: str | None = "auto",
) -> httpx.Response:
    headers: dict[str, str] = {}
    if event is not None:
        headers["X-GitHub-Event"] = event
    if delivery == "auto":
        headers["X-GitHub-Delivery"] = _delivery()
    elif delivery is not None:
        headers["X-GitHub-Delivery"] = delivery
    if signature == "auto":
        headers["X-Hub-Signature-256"] = _sign(body)
    elif signature is not None:
        headers["X-Hub-Signature-256"] = signature
    return await client.post("/v1/github/webhook", content=body, headers=headers)


async def test_a_valid_delivery_is_accepted_and_queued(client: httpx.AsyncClient, recorder: Recorder) -> None:
    response = await _post(client, _check_run())

    assert response.status_code == 200
    assert response.json()["data"] == {"status": "accepted"}
    assert [e for _, e in recorder.github] == ["check_run"]


@pytest.mark.parametrize("signature", [None, "", "sha256=" + "0" * 64, "nonsense", "sha1=abc"])
async def test_a_missing_or_bad_signature_is_refused_before_anything_else(
    client: httpx.AsyncClient, recorder: Recorder, signature: str | None
) -> None:
    response = await _post(client, _check_run(), signature=signature)

    assert response.status_code == 401
    assert recorder.github == []


async def test_a_signature_made_with_another_secret_is_refused(
    client: httpx.AsyncClient, recorder: Recorder
) -> None:
    body = _check_run()

    response = await _post(client, body, signature=_sign(body, "x" * 32))

    assert response.status_code == 401
    assert recorder.github == []


async def test_a_body_changed_after_signing_is_refused(client: httpx.AsyncClient, recorder: Recorder) -> None:
    signature = _sign(_check_run())

    response = await _post(client, _check_run(sha="d" * 40), signature=signature)

    assert response.status_code == 401
    assert recorder.github == []


async def test_a_replayed_delivery_id_is_deduplicated(client: httpx.AsyncClient, recorder: Recorder) -> None:
    same = _delivery()
    first = await _post(client, _check_run(), delivery=same)
    second = await _post(client, _check_run(), delivery=same)

    assert first.json()["data"]["status"] == "accepted"
    assert second.json()["data"]["status"] == "duplicate"
    assert len(recorder.github) == 1


async def test_an_oversized_body_is_refused(client: httpx.AsyncClient, recorder: Recorder) -> None:
    body = b'{"pad": "' + b"a" * (2 * 1024 * 1024) + b'"}'

    response = await _post(client, body)

    assert response.status_code == 413
    assert recorder.github == []


async def test_an_unknown_repository_is_rejected(client: httpx.AsyncClient, recorder: Recorder) -> None:
    response = await _post(client, _check_run(repo="evil/other"))

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "repository_not_allowed"
    assert recorder.github == []


async def test_a_forged_installation_for_a_known_repository_is_not_queued(
    client: httpx.AsyncClient, recorder: Recorder, db_session: object, session_factory: object
) -> None:
    import sqlalchemy as sa
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    factory = cast("async_sessionmaker[AsyncSession]", session_factory)
    async with factory() as session, session.begin():
        await session.execute(sa.text("UPDATE repositories SET installation_id = 111"))

    wrong = await _post(client, _check_run(installation=999), delivery=_delivery())
    right_id = _delivery()
    right = await _post(client, _check_run(installation=111), delivery=right_id)

    assert wrong.status_code == 403
    assert right.status_code == 200
    assert recorder.github == [(right_id, "check_run")]


@pytest.mark.parametrize(
    ("event", "delivery"),
    [(None, "auto"), ("Check Run!", "auto"), ("check_run", None), ("check_run", "short")],
)
async def test_bad_event_or_delivery_headers_are_refused(
    client: httpx.AsyncClient, recorder: Recorder, event: str | None, delivery: str | None
) -> None:
    response = await _post(client, _check_run(), event=event, delivery=delivery)

    assert response.status_code == 400
    assert recorder.github == []


async def test_ping_is_answered_and_not_queued(client: httpx.AsyncClient, recorder: Recorder) -> None:
    response = await _post(client, b"{}", event="ping")

    assert response.json()["data"] == {"status": "pong"}
    assert recorder.github == []


async def test_non_json_and_non_object_bodies_are_refused(
    client: httpx.AsyncClient, recorder: Recorder
) -> None:
    assert (await _post(client, b"not json", delivery=_delivery())).status_code == 400
    assert (await _post(client, b"[1, 2]", delivery=_delivery())).status_code == 400
    assert (await _post(client, b"{}", delivery=_delivery())).status_code == 400  # no repository
    assert recorder.github == []


async def test_events_the_service_does_nothing_for_are_ignored(
    client: httpx.AsyncClient, recorder: Recorder
) -> None:
    body = json.dumps({"action": "labeled", "repository": {"full_name": "acme/shop"}}).encode()

    response = await _post(client, body, event="pull_request")

    assert response.json()["data"] == {"status": "ignored"}
    assert recorder.github == []


async def test_without_a_secret_the_endpoint_does_not_exist(settings: Settings, seeded: str) -> None:
    app = create_app(settings, cast(TaskDispatcher, Recorder()))
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
            response = await http.post("/v1/github/webhook", content=b"{}")
        assert response.status_code == 404
    finally:
        await app.state.engine.dispose()
