from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr

from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.errors import AppError
from aegis_sdlc.main import create_app
from aegis_sdlc.security.keys import SigningUnavailableError

pytestmark = pytest.mark.integration


@pytest.fixture
async def app(settings: Settings) -> AsyncIterator[FastAPI]:
    application = create_app(settings)
    yield application
    await application.state.engine.dispose()


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        yield http


async def test_healthz(client: httpx.AsyncClient) -> None:
    response = await client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"success": True, "data": {"status": "ok"}, "error": None}


async def test_readyz_with_database_up(client: httpx.AsyncClient) -> None:
    response = await client.get("/readyz")
    assert response.status_code == 200
    assert response.json() == {"success": True, "data": {"status": "ready"}, "error": None}


async def test_readyz_reports_unreachable_database_in_the_envelope(settings: Settings) -> None:
    broken = settings.model_copy(
        update={"database_url": SecretStr("postgresql+asyncpg://nobody:x@127.0.0.1:1/none")}
    )
    application = create_app(broken)
    try:
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            response = await http.get("/readyz")
    finally:
        await application.state.engine.dispose()
    assert response.status_code == 503
    body = response.json()
    assert body["success"] is False
    assert body["data"] is None
    assert body["error"]["code"] == "not_ready"


async def test_jwks_is_plain_and_carries_the_configured_kid(client: httpx.AsyncClient) -> None:
    response = await client.get("/.well-known/jwks.json")
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"keys"}
    (key,) = body["keys"]
    assert key["kid"] == "sdlc-test"
    assert (key["kty"], key["crv"], key["alg"]) == ("OKP", "Ed25519", "EdDSA")
    assert len(base64.urlsafe_b64decode(key["x"] + "==")) == 32
    assert "d" not in key


async def test_unknown_path_uses_the_error_envelope(client: httpx.AsyncClient) -> None:
    response = await client.get("/nope")
    assert response.status_code == 404
    assert response.json() == {
        "success": False,
        "data": None,
        "error": {"code": "http_404", "message": "Not Found", "details": {}},
    }


async def test_wrong_method_uses_the_error_envelope(client: httpx.AsyncClient) -> None:
    response = await client.post("/healthz")
    assert response.status_code == 405
    assert response.json()["error"]["code"] == "http_405"


async def test_app_error_and_unexpected_error_are_enveloped(app: FastAPI) -> None:
    @app.get("/raises-app-error")
    async def raises_app_error() -> None:
        raise AppError(status_code=409, code="conflict", message="Already there", details={"id": "x"})

    @app.get("/raises-unexpected")
    async def raises_unexpected() -> None:
        raise RuntimeError("secret internals")

    @app.get("/needs-int")
    async def needs_int(n: int) -> int:
        return n

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        conflict = await http.get("/raises-app-error")
        crash = await http.get("/raises-unexpected")
        invalid = await http.get("/needs-int", params={"n": "abc"})

    assert conflict.status_code == 409
    assert conflict.json()["error"] == {
        "code": "conflict",
        "message": "Already there",
        "details": {"id": "x"},
    }
    assert crash.status_code == 500
    assert crash.json()["error"]["code"] == "internal_error"
    assert "secret" not in crash.text
    assert invalid.status_code == 422
    error = invalid.json()["error"]
    assert error["code"] == "validation_error"
    assert error["details"]["fields"] == [
        {"location": ["query", "n"], "message": error["details"]["fields"][0]["message"]}
    ]
    assert "abc" not in invalid.text


def test_missing_signing_key_stops_start_up(settings: Settings, tmp_path: Path) -> None:
    missing = settings.model_copy(update={"signing_key_file": tmp_path / "absent.pem"})
    with pytest.raises(SigningUnavailableError):
        create_app(missing)


async def test_every_response_has_a_request_id(client: httpx.AsyncClient) -> None:
    given = await client.get("/healthz", headers={"X-Request-ID": "trace-12345678"})
    assert given.headers["x-request-id"] == "trace-12345678"
    made = await client.get("/healthz", headers={"X-Request-ID": "bad id\n"})
    assert made.headers["x-request-id"] != "bad id\n" and len(made.headers["x-request-id"]) == 32


async def test_metrics_are_in_prometheus_text(client: httpx.AsyncClient) -> None:
    response = await client.get("/metrics")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    body = response.text
    for name in ("sdlc_work_items", "sdlc_stage_runs", "sdlc_decisions", "sdlc_events_undelivered"):
        assert f"# TYPE {name} gauge" in body
