import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from sdlc_public_api.app import create_app
from sdlc_public_api.jws import verify_token
from sdlc_public_api.keys import public_jwks

from .conftest import AEGIS_BASE, AEGIS_EVENTS, AEGIS_ID, GATEWAY_ID, SDLC_BASE, SDLC_ID, Env

MIB = 1024 * 1024


def _code(response: httpx.Response) -> str:
    body: dict[str, Any] = response.json()
    assert body["success"] is False
    assert body["data"] is None
    return str(body["error"]["code"])


def _verify_gateway_token(env: Env, request: httpx.Request, *, aud: str) -> dict[str, Any]:
    token = request.headers["authorization"].removeprefix("Bearer ")
    return verify_token(
        token,
        public_jwks(env.gateway),
        expected_iss=GATEWAY_ID,
        expected_aud=aud,
        body=request.content,
        max_lifetime=env.settings.token_lifetime_seconds,
        skew=env.settings.clock_skew_seconds,
    )


async def test_healthz(env: Env) -> None:
    response = await env.client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_jwks_publishes_gateway_key(env: Env) -> None:
    response = await env.client.get("/.well-known/jwks.json")

    assert response.status_code == 200
    assert response.json() == {"keys": [env.gateway.public_jwk()]}


async def test_docs_are_off_by_default(env: Env) -> None:
    for path in ("/docs", "/openapi.yaml", "/openapi.json", "/redoc"):
        response = await env.client.get(path)

        assert response.status_code == 404
        assert _code(response) == "not_found"


_CONTRACT = """\
openapi: 3.1.0
info:
  title: Aegis SDLC service
  version: 1.0.0
  description: Long notes on tokens and events.
servers:
  - url: https://aegis-sdlc:8000
paths:
  /v1/work-items:
    post: {summary: Submit an approved code fix, responses: {'202': {description: Accepted}}}
  /v1/repositories/register:
    post: {summary: Register a repository, responses: {'200': {description: OK}}}
  /v1/incidents/{incident_key}/closure:
    post: {summary: Close an incident, responses: {'200': {description: OK}}}
  /api/v1/sdlc/approvals/{approval_id}:
    get: {summary: Confirm an approval, responses: {'200': {description: OK}}}
  /.well-known/jwks.json:
    get: {summary: The service's public signing keys, responses: {'200': {description: OK}}}
  /readyz:
    get: {summary: Readiness, responses: {'200': {description: OK}}}
"""


async def test_docs_show_the_contract_as_this_gateway_when_configured(env: Env, tmp_path: Path) -> None:
    contract = tmp_path / "contract.yaml"
    contract.write_text(_CONTRACT, encoding="utf-8")
    settings = env.settings.model_copy(update={"openapi_file": contract})
    async with httpx.AsyncClient() as upstream:
        app = create_app(settings, http=upstream, redis=env.redis, signer=env.gateway)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://gateway.test") as client:
            response = await client.get("/openapi.json")
            page = await client.get("/docs")

    assert response.status_code == 200
    document = response.json()
    assert document["info"]["title"] == "SDLC Public API"
    assert "Long notes on tokens and events." in document["info"]["description"]
    assert "<details>" in document["info"]["description"]
    assert document["servers"] == [{"url": "/", "description": "This gateway"}]
    assert "/readyz" not in document["paths"]
    tags = {path: next(iter(item.values()))["tags"] for path, item in document["paths"].items()}
    assert tags == {
        "/v1/work-items": ["Work items"],
        "/v1/repositories/register": ["Repositories"],
        "/v1/incidents/{incident_key}/closure": ["Incidents"],
        "/api/v1/sdlc/approvals/{approval_id}": ["Calls to Aegis"],
        "/.well-known/jwks.json": ["Gateway"],
    }
    assert document["paths"]["/.well-known/jwks.json"]["get"]["summary"] == "The gateway's public signing keys"
    assert page.status_code == 200
    assert "/openapi.json" in page.text
    assert "<title>SDLC Public API</title>" in page.text


async def test_aegis_request_is_forwarded_with_gateway_token(env: Env) -> None:
    route = env.router.post(f"{SDLC_BASE}/v1/work-items/abc/cancel").mock(
        return_value=httpx.Response(200, content=b'{"ok":true}', headers={"content-type": "application/json"})
    )
    body = b'{"reason":"x"}'

    response = await env.client.post(
        "/v1/work-items/abc/cancel?force=1&x=a%20b",
        content=body,
        headers=env.aegis_headers(
            body, extra={"Content-Type": "application/json", "Idempotency-Key": "key-1", "X-Other": "no"}
        ),
    )

    assert response.status_code == 200
    assert response.content == b'{"ok":true}'
    assert response.headers["content-type"] == "application/json"
    sent = route.calls.last.request
    assert str(sent.url) == f"{SDLC_BASE}/v1/work-items/abc/cancel?force=1&x=a%20b"
    assert sent.content == body
    assert sent.headers["idempotency-key"] == "key-1"
    assert sent.headers["content-type"] == "application/json"
    assert "x-other" not in sent.headers
    claims = _verify_gateway_token(env, sent, aud=SDLC_ID)
    assert claims["iss"] == GATEWAY_ID


async def test_upstream_status_and_body_pass_through(env: Env) -> None:
    env.router.get(f"{SDLC_BASE}/v1/events").mock(
        return_value=httpx.Response(409, content=b"nope", headers={"content-type": "text/plain"})
    )

    response = await env.client.get("/v1/events?after=3", headers=env.aegis_headers())

    assert response.status_code == 409
    assert response.content == b"nope"
    assert response.headers["content-type"] == "text/plain"


async def test_incidents_route_is_forwarded(env: Env) -> None:
    route = env.router.delete(f"{SDLC_BASE}/v1/incidents/INC-1/work").mock(return_value=httpx.Response(204))

    response = await env.client.delete("/v1/incidents/INC-1/work", headers=env.aegis_headers())

    assert response.status_code == 204
    assert route.call_count == 1


async def test_tampered_body_is_refused(env: Env) -> None:
    route = env.router.post(f"{SDLC_BASE}/v1/work-items/abc/cancel").mock(return_value=httpx.Response(200))
    headers = env.aegis_headers(b'{"reason":"x"}')

    response = await env.client.post("/v1/work-items/abc/cancel", content=b'{"reason":"y"}', headers=headers)

    assert response.status_code == 401
    assert _code(response) == "body_mismatch"
    assert response.json()["error"]["message"] == "Authentication failed"
    assert route.call_count == 0


async def test_sdlc_token_on_aegis_route_is_wrong_issuer(env: Env) -> None:
    route = env.router.get(f"{SDLC_BASE}/v1/events").mock(return_value=httpx.Response(200))

    response = await env.client.get("/v1/events", headers=env.sdlc_headers())

    assert response.status_code == 401
    assert _code(response) == "wrong_issuer"
    assert route.call_count == 0


async def test_aegis_token_on_sdlc_route_is_wrong_issuer(env: Env) -> None:
    route = env.router.get(f"{AEGIS_BASE}/api/v1/sdlc/context").mock(return_value=httpx.Response(200))

    response = await env.client.get("/api/v1/sdlc/context", headers=env.aegis_headers())

    assert response.status_code == 401
    assert _code(response) == "wrong_issuer"
    assert route.call_count == 0


async def test_missing_and_garbled_authorization_are_malformed(env: Env) -> None:
    env.router.get(f"{SDLC_BASE}/v1/events").mock(return_value=httpx.Response(200))

    missing = await env.client.get("/v1/events")
    garbled = await env.client.get("/v1/events", headers={"Authorization": "Bearer not.a.token"})
    wrong_scheme = await env.client.get("/v1/events", headers={"Authorization": "Basic abc"})

    for response in (missing, garbled, wrong_scheme):
        assert response.status_code == 401
        assert _code(response) == "malformed"


async def test_replayed_jti_is_refused(env: Env) -> None:
    route = env.router.get(f"{SDLC_BASE}/v1/events").mock(return_value=httpx.Response(200))
    headers = env.aegis_headers()

    first = await env.client.get("/v1/events", headers=headers)
    second = await env.client.get("/v1/events", headers=headers)

    assert first.status_code == 200
    assert second.status_code == 401
    assert _code(second) == "replayed"
    assert route.call_count == 1


async def test_jti_is_stored_with_expiry(env: Env) -> None:
    env.router.get(f"{SDLC_BASE}/v1/events").mock(return_value=httpx.Response(200))
    headers = env.aegis_headers()

    await env.client.get("/v1/events", headers=headers)

    keys = [key async for key in env.redis.scan_iter("jti:aegis:*")]
    assert len(keys) == 1
    ttl = await env.redis.ttl(keys[0])
    assert 60 <= ttl <= 90  # lifetime 60 + skew 30


async def test_wrong_audience_is_refused(env: Env) -> None:
    from sdlc_public_api.jws import make_token

    token, _ = make_token(env.aegis, iss=AEGIS_ID, aud="someone-else", body=b"")

    response = await env.client.get("/v1/events", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 401
    assert _code(response) == "wrong_audience"


async def test_jwks_unavailable_is_503(env: Env) -> None:
    from .conftest import AEGIS_JWKS

    env.router.get(AEGIS_JWKS).mock(return_value=httpx.Response(500))

    response = await env.client.get("/v1/events", headers=env.aegis_headers())

    assert response.status_code == 503
    assert _code(response) == "jwks_unavailable"


async def test_replay_store_down_is_503(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    route = env.router.get(f"{SDLC_BASE}/v1/events").mock(return_value=httpx.Response(200))

    async def unreachable(*_: Any, **__: Any) -> None:
        raise ConnectionError("replay store down")

    monkeypatch.setattr(env.redis, "set", unreachable)

    response = await env.client.get("/v1/events", headers=env.aegis_headers())

    assert response.status_code == 503
    assert _code(response) == "store_unavailable"
    assert route.call_count == 0


async def test_empty_work_items_subpath_is_not_forwarded(env: Env) -> None:
    route = env.router.post(url__startswith=SDLC_BASE).mock(return_value=httpx.Response(202))
    body = json.dumps({}).encode()

    response = await env.client.post("/v1/work-items/", content=body, headers=env.aegis_headers(body))

    assert response.status_code == 404
    assert route.call_count == 0


async def test_dot_segments_are_refused(env: Env) -> None:
    route = env.router.get(url__startswith=SDLC_BASE).mock(return_value=httpx.Response(200))

    response = await env.client.get("/v1/incidents/%2e%2e/%2e%2e/admin", headers=env.aegis_headers())

    assert response.status_code == 400
    assert _code(response) == "invalid_path"
    assert route.call_count == 0


async def test_llm_route_is_forwarded_to_aegis_with_long_timeout(env: Env) -> None:
    route = env.router.post(f"{AEGIS_BASE}/api/v1/internal/llm/coder/complete").mock(
        return_value=httpx.Response(200, json={"success": True})
    )
    body = b'{"messages":[]}'

    response = await env.client.post(
        "/api/v1/internal/llm/coder/complete",
        content=body,
        headers=env.sdlc_headers(body, extra={"Content-Type": "application/json"}),
    )

    assert response.status_code == 200
    sent = route.calls.last.request
    assert sent.content == body
    assert sent.extensions["timeout"]["read"] == 120.0
    claims = _verify_gateway_token(env, sent, aud=AEGIS_ID)
    assert claims["iss"] == GATEWAY_ID


async def test_sdlc_route_is_forwarded_to_aegis_with_default_timeout(env: Env) -> None:
    route = env.router.get(f"{AEGIS_BASE}/api/v1/sdlc/approvals/APR-1").mock(return_value=httpx.Response(200))

    response = await env.client.get("/api/v1/sdlc/approvals/APR-1?x=1", headers=env.sdlc_headers())

    assert response.status_code == 200
    sent = route.calls.last.request
    assert sent.url.query == b"x=1"
    assert sent.extensions["timeout"]["read"] == 30.0


async def test_events_route_keeps_the_original_jti(env: Env) -> None:
    route = env.router.post(AEGIS_EVENTS).mock(return_value=httpx.Response(200))
    body = b'{"event_id":"evt-1"}'

    response = await env.client.post("/v1/client-events", content=body, headers=env.sdlc_headers(body, jti="evt-1"))

    assert response.status_code == 200
    sent = route.calls.last.request
    claims = _verify_gateway_token(env, sent, aud=AEGIS_ID)
    assert claims["jti"] == "evt-1"
    assert sent.content == body


async def test_other_forwards_use_a_fresh_jti(env: Env) -> None:
    route = env.router.post(f"{AEGIS_BASE}/api/v1/sdlc/x").mock(return_value=httpx.Response(200))

    await env.client.post("/api/v1/sdlc/x", content=b"{}", headers=env.sdlc_headers(b"{}", jti="orig"))

    claims = _verify_gateway_token(env, route.calls.last.request, aud=AEGIS_ID)
    assert claims["jti"] != "orig"


async def test_upstream_down_is_502(env: Env) -> None:
    env.router.get(f"{SDLC_BASE}/v1/events").mock(side_effect=httpx.ConnectError("down"))

    response = await env.client.get("/v1/events", headers=env.aegis_headers())

    assert response.status_code == 502
    assert _code(response) == "upstream_unavailable"


async def test_upstream_timeout_is_502(env: Env) -> None:
    env.router.post(AEGIS_EVENTS).mock(side_effect=httpx.ReadTimeout("slow"))

    response = await env.client.post("/v1/client-events", content=b"{}", headers=env.sdlc_headers(b"{}"))

    assert response.status_code == 502
    assert _code(response) == "upstream_unavailable"


async def test_declared_body_over_the_limit_is_413_before_auth(env: Env) -> None:
    route = env.router.post(url__startswith=SDLC_BASE).mock(return_value=httpx.Response(202))
    body = b"x" * (env.settings.max_body_bytes + 1)

    response = await env.client.post("/v1/work-items/abc/cancel", content=body, headers=env.aegis_headers(body))

    assert response.status_code == 413
    assert _code(response) == "body_too_large"
    assert route.call_count == 0
    assert [key async for key in env.redis.scan_iter("jti:*")] == []  # auth never ran, so no jti was stored


async def test_body_over_the_limit_without_content_length_is_413(env: Env) -> None:
    route = env.router.post(url__startswith=SDLC_BASE).mock(return_value=httpx.Response(202))
    body = b"x" * (env.settings.max_body_bytes + 1)

    async def chunks() -> AsyncIterator[bytes]:
        for start in range(0, len(body), 65_536):
            yield body[start : start + 65_536]

    request = env.client.build_request(
        "POST", "/v1/work-items/abc/cancel", content=chunks(), headers=env.aegis_headers(body)
    )
    assert "content-length" not in request.headers

    response = await env.client.send(request)

    assert response.status_code == 413
    assert _code(response) == "body_too_large"
    assert route.call_count == 0


async def test_llm_body_of_2_mib_is_forwarded(env: Env) -> None:
    route = env.router.post(f"{AEGIS_BASE}/api/v1/internal/llm/coder/complete").mock(
        return_value=httpx.Response(200, json={"success": True})
    )
    body = b"x" * (2 * MIB)

    response = await env.client.post(
        "/api/v1/internal/llm/coder/complete", content=body, headers=env.sdlc_headers(body)
    )

    assert response.status_code == 200
    assert route.call_count == 1
    assert route.calls.last.request.content == body


async def test_llm_body_over_4_mib_is_413_before_auth(env: Env) -> None:
    route = env.router.post(url__startswith=AEGIS_BASE).mock(return_value=httpx.Response(200))
    body = b"x" * (5 * MIB)

    response = await env.client.post(
        "/api/v1/internal/llm/coder/complete", content=body, headers=env.sdlc_headers(body)
    )

    assert response.status_code == 413
    assert _code(response) == "body_too_large"
    assert route.call_count == 0
    assert [key async for key in env.redis.scan_iter("jti:*")] == []  # auth never ran, so no jti was stored


async def test_llm_body_over_4_mib_without_content_length_is_413(env: Env) -> None:
    route = env.router.post(url__startswith=AEGIS_BASE).mock(return_value=httpx.Response(200))
    body = b"x" * (5 * MIB)

    async def chunks() -> AsyncIterator[bytes]:
        for start in range(0, len(body), 65_536):
            yield body[start : start + 65_536]

    request = env.client.build_request(
        "POST", "/api/v1/internal/llm/coder/complete", content=chunks(), headers=env.sdlc_headers(body)
    )
    assert "content-length" not in request.headers

    response = await env.client.send(request)

    assert response.status_code == 413
    assert _code(response) == "body_too_large"
    assert route.call_count == 0


async def test_model_sized_body_on_another_route_is_413(env: Env) -> None:
    route = env.router.post(url__startswith=AEGIS_BASE).mock(return_value=httpx.Response(200))
    body = b"x" * (2 * MIB)

    response = await env.client.post("/api/v1/sdlc/x", content=body, headers=env.sdlc_headers(body))

    assert response.status_code == 413
    assert _code(response) == "body_too_large"
    assert route.call_count == 0
