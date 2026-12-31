"""The review fixes: key rotation and stale key sets, request binding, rate and size limits, atomic daily slots,
the allow-list on later actions, request ids and safe headers, readiness and metrics."""

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import SecretStr

from sdlc_public_api.app import create_app
from sdlc_public_api.jwks import JwksCache, JwksUnavailableError
from sdlc_public_api.jws import TokenError, make_token, verify_signed, verify_token
from sdlc_public_api.keys import LocalKeySigner, SigningUnavailableError, public_jwks, read_extra_jwks

from .conftest import (
    AEGIS_BASE,
    AEGIS_ID,
    AEGIS_JWKS,
    GATEWAY_ID,
    SDLC_BASE,
    SDLC_ID,
    Env,
    approval_envelope,
    work_item,
)

WORK_ITEMS_URL = f"{SDLC_BASE}/v1/work-items"
APPROVAL_URL = f"{AEGIS_BASE}/api/v1/sdlc/approvals/APR-1"


def _code(response: httpx.Response) -> str:
    return str(response.json()["error"]["code"])


def _bound_headers(env: Env, method: str, path: str, body: bytes = b"") -> dict[str, str]:
    token, _ = make_token(env.aegis, iss=AEGIS_ID, aud=GATEWAY_ID, body=body, method=method, path=path)
    return {"Authorization": f"Bearer {token}"}


async def _gateway(env: Env, **settings: Any) -> httpx.AsyncClient:
    """Another gateway over the same doubles, with some settings changed."""
    app = create_app(
        env.settings.model_copy(update=settings), http=httpx.AsyncClient(), redis=env.redis, signer=env.gateway
    )
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway.test")


# ---- callers' keys: rotation and outages ---------------------------------------------------------------------


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


async def test_a_token_with_a_new_key_id_fetches_the_key_set_again_at_most_every_30_seconds(env: Env) -> None:
    old = LocalKeySigner(Ed25519PrivateKey.generate(), "aegis-old")
    new = LocalKeySigner(Ed25519PrivateKey.generate(), "aegis-new")
    route = env.router.get("https://keys.test/jwks").mock(return_value=httpx.Response(200, json=public_jwks(old)))
    clock = _Clock()
    async with httpx.AsyncClient() as http:
        cache = JwksCache(http, 300, refetch_seconds=30, clock=clock)
        assert await cache.get("https://keys.test/jwks", "aegis-old") == public_jwks(old)
        route.mock(return_value=httpx.Response(200, json=public_jwks(new)))
        clock.now += 5
        # within 30 s of the last fetch an unknown key id gets the cached set (the token fails as unknown_kid)
        assert await cache.get("https://keys.test/jwks", "aegis-new") == public_jwks(old)
        clock.now += 30
        assert await cache.get("https://keys.test/jwks", "aegis-new") == public_jwks(new)
    assert route.call_count == 2


async def test_a_key_set_that_cannot_be_fetched_is_served_stale_for_a_while(env: Env) -> None:
    signer = LocalKeySigner(Ed25519PrivateKey.generate(), "k")
    route = env.router.get("https://keys.test/jwks").mock(return_value=httpx.Response(200, json=public_jwks(signer)))
    clock = _Clock()
    async with httpx.AsyncClient() as http:
        cache = JwksCache(http, 300, stale_seconds=3600, clock=clock)
        await cache.get("https://keys.test/jwks")
        route.mock(return_value=httpx.Response(503))
        clock.now += 300 + 3000
        assert await cache.get("https://keys.test/jwks") == public_jwks(signer)
        clock.now += 700
        with pytest.raises(JwksUnavailableError):
            await cache.get("https://keys.test/jwks")


async def test_the_gateway_accepts_a_callers_rotated_key_at_once(env: Env) -> None:
    rotated = LocalKeySigner(Ed25519PrivateKey.generate(), "aegis-2")
    env.router.get(f"{SDLC_BASE}/v1/events").mock(return_value=httpx.Response(200, json={"success": True}))
    token, _ = make_token(rotated, iss=AEGIS_ID, aud=GATEWAY_ID, body=b"")
    async with await _gateway(env, jwks_refetch_seconds=0) as client:
        # the gateway caches Aegis's key set while it has only aegis-1
        assert (await client.get("/v1/events", headers=env.aegis_headers())).status_code == 200
        env.router.get(AEGIS_JWKS).mock(
            return_value=httpx.Response(200, json={"keys": [env.aegis.public_jwk(), rotated.public_jwk()]})
        )
        # a token signed with aegis-2 makes it fetch the set again instead of refusing from its cache
        response = await client.get("/v1/events", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200


def test_the_gateway_publishes_extra_public_keys_for_a_rotation(env: Env, tmp_path: Path) -> None:
    upcoming = LocalKeySigner(Ed25519PrivateKey.generate(), "public-api-2")
    path = tmp_path / "extra.json"
    path.write_text(json.dumps({"keys": [upcoming.public_jwk(), env.gateway.public_jwk()]}), encoding="utf-8")
    published = public_jwks(env.gateway, read_extra_jwks(path))
    assert [k["kid"] for k in published["keys"]] == ["public-api-1", "public-api-2"]

    private = {**upcoming.public_jwk(), "d": "secret"}
    path.write_text(json.dumps({"keys": [private]}), encoding="utf-8")
    with pytest.raises(SigningUnavailableError):
        read_extra_jwks(path)


# ---- tokens bound to the request -------------------------------------------------------------------------------


async def test_a_token_naming_another_method_or_path_is_refused(env: Env) -> None:
    env.router.get(f"{SDLC_BASE}/v1/events").mock(return_value=httpx.Response(200, json={"success": True}))

    good = await env.client.get("/v1/events", headers=_bound_headers(env, "GET", "/v1/events"))
    other_path = await env.client.get("/v1/events", headers=_bound_headers(env, "GET", "/v1/work-items/x"))
    other_method = await env.client.get("/v1/events", headers=_bound_headers(env, "POST", "/v1/events"))

    assert good.status_code == 200
    assert (other_path.status_code, _code(other_path)) == (401, "wrong_request")
    assert (other_method.status_code, _code(other_method)) == (401, "wrong_request")


async def test_binding_can_be_required(env: Env) -> None:
    env.router.get(f"{SDLC_BASE}/v1/events").mock(return_value=httpx.Response(200, json={"success": True}))
    async with await _gateway(env, require_request_binding=True) as client:
        unbound = await client.get("/v1/events", headers=env.aegis_headers())
        bound = await client.get("/v1/events", headers=_bound_headers(env, "GET", "/v1/events"))
    assert (unbound.status_code, _code(unbound)) == (401, "unbound")
    assert bound.status_code == 200


async def test_the_gateways_own_tokens_name_the_upstream_request(env: Env) -> None:
    route = env.router.post(f"{SDLC_BASE}/v1/work-items/abc/cancel").mock(return_value=httpx.Response(202))
    body = b'{"by":"a","reason":"r"}'
    await env.client.post("/v1/work-items/abc/cancel", content=body, headers=env.aegis_headers(body))
    sent = route.calls.last.request
    claims = verify_token(
        sent.headers["authorization"].removeprefix("Bearer "),
        public_jwks(env.gateway),
        expected_iss=GATEWAY_ID,
        expected_aud=SDLC_ID,
        body=body,
        max_lifetime=60,
        skew=30,
        method="POST",
        path="/v1/work-items/abc/cancel",
        require_binding=True,
    )
    assert (claims["htm"], claims["htu"]) == ("POST", "/v1/work-items/abc/cancel")


def test_the_signature_is_checked_without_the_body(env: Env) -> None:
    token, _ = make_token(env.aegis, iss=AEGIS_ID, aud=GATEWAY_ID, body=b"the body")
    keys = public_jwks(env.aegis)
    claims = verify_signed(token, keys, expected_iss=AEGIS_ID, expected_aud=GATEWAY_ID, max_lifetime=60, skew=30)
    assert claims["iss"] == AEGIS_ID
    with pytest.raises(TokenError) as raised:
        verify_signed(token, keys, expected_iss=AEGIS_ID, expected_aud="someone-else", max_lifetime=60, skew=30)
    assert raised.value.code == "wrong_audience"


# ---- rate and size limits ----------------------------------------------------------------------------------------


async def test_a_caller_past_its_rate_gets_429_with_retry_after(env: Env) -> None:
    env.router.get(f"{SDLC_BASE}/v1/events").mock(return_value=httpx.Response(200, json={"success": True}))
    async with await _gateway(env, rate_limit_per_minute=2) as client:
        answers = [await client.get("/v1/events", headers=env.aegis_headers()) for _ in range(3)]
    assert [a.status_code for a in answers[:2]] == [200, 200]
    assert (answers[2].status_code, _code(answers[2])) == (429, "rate_limited")
    assert 1 <= int(answers[2].headers["retry-after"]) <= 60


async def test_an_upstream_answer_over_the_limit_is_502(env: Env) -> None:
    env.router.get(f"{SDLC_BASE}/v1/events").mock(return_value=httpx.Response(200, content=b"x" * 5000))
    async with await _gateway(env, max_response_bytes=4096) as client:
        response = await client.get("/v1/events", headers=env.aegis_headers())
    assert (response.status_code, _code(response)) == (502, "upstream_response_too_large")


# ---- headers and request ids ------------------------------------------------------------------------------------


async def test_only_safe_upstream_headers_come_back_and_the_request_id_goes_both_ways(env: Env) -> None:
    route = env.router.get(f"{SDLC_BASE}/v1/events").mock(
        return_value=httpx.Response(
            200,
            json={"success": True},
            headers={
                "retry-after": "5",
                "set-cookie": "s=1",
                "location": "http://10.0.0.5/internal",
                "server": "internal/1.0",
                "x-internal": "yes",
            },
        )
    )
    response = await env.client.get("/v1/events", headers={**env.aegis_headers(), "X-Request-ID": "req-12345678"})

    assert response.headers["retry-after"] == "5"
    for hidden in ("set-cookie", "location", "x-internal"):
        assert hidden not in response.headers
    assert response.headers["x-request-id"] == "req-12345678"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert route.calls.last.request.headers["x-request-id"] == "req-12345678"

    odd = await env.client.get("/v1/events", headers={**env.aegis_headers(), "X-Request-ID": "bad id\x01"})
    assert odd.headers["x-request-id"] != "bad id\x01" and len(odd.headers["x-request-id"]) == 32


# ---- the daily limit is taken atomically -------------------------------------------------------------------------


async def test_two_requests_for_the_last_slot_create_one_item(env: Env) -> None:
    for approval_id in ("APR-1", "APR-2"):
        env.router.get(APPROVAL_URL.replace("APR-1", approval_id)).mock(
            return_value=httpx.Response(200, json=approval_envelope(approval_id=approval_id))
        )
    upstream = env.router.post(WORK_ITEMS_URL).mock(
        return_value=httpx.Response(202, json={"success": True, "data": {"id": "item-1"}})
    )
    await env.redis.set(_counter_key(), env.settings.daily_pr_limit - 1)

    async def submit(key: str) -> httpx.Response:
        body = json.dumps(work_item(approval_id="APR-1" if key == "a" else "APR-2")).encode()
        headers = env.aegis_headers(body, extra={"Content-Type": "application/json", "Idempotency-Key": key})
        return await env.client.post("/v1/work-items", content=body, headers=headers)

    answers = await asyncio.gather(submit("a"), submit("b"))

    assert sorted(a.status_code for a in answers) == [202, 422]
    assert upstream.call_count == 1
    assert int(await env.redis.get(_counter_key()) or 0) == env.settings.daily_pr_limit


async def test_a_failed_forward_gives_the_slot_back(env: Env) -> None:
    env.router.get(APPROVAL_URL).mock(return_value=httpx.Response(200, json=approval_envelope()))
    env.router.post(WORK_ITEMS_URL).mock(side_effect=httpx.ConnectError("down"))
    body = json.dumps(work_item()).encode()

    response = await env.client.post("/v1/work-items", content=body, headers=env.aegis_headers(body))

    assert (response.status_code, _code(response)) == (502, "upstream_unavailable")
    assert int(await env.redis.get(_counter_key()) or 0) == 0


def _counter_key() -> str:
    from datetime import UTC, datetime

    return f"prlimit:aegis:github/acme/shop:{datetime.now(UTC).strftime('%Y-%m-%d')}"


# ---- later actions on a work item: its repository must still be allowed -----------------------------------------


async def _create(env: Env) -> str:
    env.router.get(APPROVAL_URL).mock(return_value=httpx.Response(200, json=approval_envelope()))
    env.router.post(WORK_ITEMS_URL).mock(
        return_value=httpx.Response(202, json={"success": True, "data": {"id": "item-7", "repository": "Acme/Shop"}})
    )
    body = json.dumps(work_item()).encode()
    response = await env.client.post("/v1/work-items", content=body, headers=env.aegis_headers(body))
    assert response.status_code == 202
    return "item-7"


async def _action(env: Env, item_id: str, action: str) -> httpx.Response:
    body = b'{"by":"alice","comments":["x"],"reason":"r","question_id":"q","answer":"a","answered_by":"b"}'
    return await env.client.post(f"/v1/work-items/{item_id}/{action}", content=body, headers=env.aegis_headers(body))


async def test_work_on_an_item_whose_repository_was_removed_is_refused_but_cancel_goes_through(env: Env) -> None:
    item_id = await _create(env)
    for action in ("answers", "changes-requested", "revert", "cancel"):
        env.router.post(f"{SDLC_BASE}/v1/work-items/{item_id}/{action}").mock(return_value=httpx.Response(202))
    assert (await _action(env, item_id, "changes-requested")).status_code == 202

    await env.redis.sadd(f"allow:removed:{AEGIS_ID}", "github/acme/shop")

    for action in ("answers", "changes-requested", "revert"):
        refused = await _action(env, item_id, action)
        assert (refused.status_code, _code(refused)) == (409, "repository_not_allowed"), action
    assert (await _action(env, item_id, "cancel")).status_code == 202


async def test_an_item_the_gateway_did_not_record_is_checked_by_its_repository_name(env: Env) -> None:
    lookup = env.router.get(f"{SDLC_BASE}/v1/work-items/old-1").mock(
        return_value=httpx.Response(200, json={"success": True, "data": {"id": "old-1", "repository": "acme/shop"}})
    )
    env.router.post(f"{SDLC_BASE}/v1/work-items/old-1/answers").mock(return_value=httpx.Response(202))
    env.router.get(f"{SDLC_BASE}/v1/work-items/gone").mock(return_value=httpx.Response(404))
    env.router.post(f"{SDLC_BASE}/v1/work-items/gone/answers").mock(return_value=httpx.Response(404))

    assert (await _action(env, "old-1", "answers")).status_code == 202
    assert lookup.call_count == 1
    # an item the SDLC service does not know is left to it to answer
    assert (await _action(env, "gone", "answers")).status_code == 404

    await env.redis.sadd(f"allow:removed:{AEGIS_ID}", "github/acme/shop")
    refused = await _action(env, "old-1", "answers")
    assert (refused.status_code, _code(refused)) == (409, "repository_not_allowed")


# ---- readiness and metrics ---------------------------------------------------------------------------------------


async def test_ready_when_redis_answers(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    assert (await env.client.get("/readyz")).json() == {"status": "ready"}

    async def down() -> None:
        raise ConnectionError("down")

    monkeypatch.setattr(env.redis, "ping", down)
    response = await env.client.get("/readyz")
    assert (response.status_code, _code(response)) == (503, "not_ready")


async def test_metrics_need_their_token_and_count_requests_and_refusals(env: Env) -> None:
    assert (await env.client.get("/metrics")).status_code == 404  # no token set: no route
    env.router.get(f"{SDLC_BASE}/v1/events").mock(return_value=httpx.Response(200, json={"success": True}))
    async with await _gateway(env, metrics_token=SecretStr("scrape-token-123")) as client:
        await client.get("/v1/events", headers=env.aegis_headers())
        await client.get("/v1/events", headers={"Authorization": "Bearer nonsense"})
        wrong = await client.get("/metrics", headers={"Authorization": "Bearer wrong"})
        scraped = await client.get("/metrics", headers={"Authorization": "Bearer scrape-token-123"})
    assert wrong.status_code == 401
    assert scraped.status_code == 200
    assert 'public_api_requests_total{route="events",status="200"}' in scraped.text
    assert 'public_api_refusals_total{code="malformed"} 1' in scraped.text


def test_an_empty_metrics_token_is_unset_and_a_short_one_refused(env: Env) -> None:
    from pydantic import ValidationError

    from sdlc_public_api.settings import Settings

    base = env.settings.model_dump()
    assert Settings(**{**base, "metrics_token": ""}).metrics_token is None
    with pytest.raises(ValidationError, match="16 characters"):
        Settings(**{**base, "metrics_token": "short"})
