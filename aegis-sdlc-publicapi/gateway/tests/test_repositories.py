import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from sdlc_public_api.jws import verify_token
from sdlc_public_api.keys import public_jwks

from .conftest import AEGIS_BASE, AEGIS_ID, GATEWAY_ID, SDLC_BASE, Env, approval_envelope, work_item

WORK_ITEMS_URL = f"{SDLC_BASE}/v1/work-items"
REGISTER_URL = f"{SDLC_BASE}/v1/repositories/register"
CHECK_URL = f"{SDLC_BASE}/v1/repositories/check"
REMOVE_URL = f"{SDLC_BASE}/v1/repositories/remove"
BILLING = {"host": "github", "owner": "Acme", "name": "Billing"}


def _register_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        **BILLING,
        "host_url": None,
        "base_branch": "main",
        "environment": "production",
        "app": {"url": "https://billing.acme.test", "version_url": None, "allow_writes": False},
    }
    body.update(overrides)
    return body


@pytest.fixture
def no_operator_file(env: Env) -> None:
    """No `PUBLIC_API_REPOSITORIES_FILE`: nothing bounds what the caller registers (with a file it is the upper bound)."""
    env.settings.repositories_file = None


async def _call(env: Env, action: str, payload: dict[str, Any]) -> httpx.Response:
    body = json.dumps(payload).encode()
    headers = env.aegis_headers(body, extra={"Content-Type": "application/json"})
    return await env.client.post(f"/v1/repositories/{action}", content=body, headers=headers)


async def _submit(env: Env, repository: dict[str, str]) -> httpx.Response:
    env.router.get(f"{AEGIS_BASE}/api/v1/sdlc/approvals/APR-1").mock(
        return_value=httpx.Response(200, json=approval_envelope(repository=repository))
    )
    body = json.dumps(work_item(repository=repository)).encode()
    headers = env.aegis_headers(body, extra={"Content-Type": "application/json", "Idempotency-Key": "k"})
    return await env.client.post("/v1/work-items", content=body, headers=headers)


def _code(response: httpx.Response) -> str:
    return str(response.json()["error"]["code"])


def _ok(data: dict[str, Any] | None = None) -> httpx.Response:
    return httpx.Response(200, json={"success": True, "data": data or {}})


@pytest.mark.usefixtures("no_operator_file")
async def test_register_is_forwarded_re_signed_and_the_repository_becomes_allowed(env: Env) -> None:
    upstream = env.router.post(REGISTER_URL).mock(return_value=_ok({"registered": True, "repository_id": "r1"}))
    work_items = env.router.post(WORK_ITEMS_URL).mock(return_value=httpx.Response(202, json={"success": True}))
    assert _code(await _submit(env, BILLING)) == "repository_not_allowed"

    response = await _call(env, "register", _register_body())

    assert response.status_code == 200
    assert response.json()["data"]["repository_id"] == "r1"
    sent = upstream.calls.last.request
    assert json.loads(sent.content) == _register_body()
    claims = verify_token(
        sent.headers["authorization"].removeprefix("Bearer "),
        public_jwks(env.gateway),
        expected_iss=GATEWAY_ID,
        expected_aud="aegis-sdlc",
        body=sent.content,
        max_lifetime=env.settings.token_lifetime_seconds,
        skew=env.settings.clock_skew_seconds,
    )
    assert claims["iss"] == GATEWAY_ID
    assert await env.redis.smembers(f"allow:added:{AEGIS_ID}") == {b"github/acme/billing"}
    # allowed now, and the default daily limit (2 in these tests) applies to it
    assert (await _submit(env, BILLING)).status_code == 202
    assert work_items.call_count == 1


@pytest.mark.usefixtures("no_operator_file")
async def test_register_is_not_allowed_when_the_service_refuses_it(env: Env) -> None:
    env.router.post(REGISTER_URL).mock(
        return_value=httpx.Response(422, json={"success": False, "data": None, "error": {"code": "validation_error"}})
    )

    response = await _call(env, "register", _register_body(environment="has space"))

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert await env.redis.smembers(f"allow:added:{AEGIS_ID}") == set()
    assert _code(await _submit(env, BILLING)) == "repository_not_allowed"


@pytest.mark.usefixtures("no_operator_file")
async def test_a_gitlab_subgroup_repository_is_added_by_its_full_name(env: Env) -> None:
    env.router.post(REGISTER_URL).mock(return_value=_ok())
    await _call(env, "register", _register_body(host="gitlab", owner="Grp/Sub", name="Svc"))

    assert await env.redis.smembers(f"allow:added:{AEGIS_ID}") == {b"gitlab/grp/sub/svc"}


@pytest.mark.usefixtures("no_operator_file")
async def test_remove_without_an_environment_stops_allowing_the_repository(env: Env) -> None:
    env.router.post(REGISTER_URL).mock(return_value=_ok())
    env.router.post(REMOVE_URL).mock(return_value=_ok({"removed": True, "scope": "repository"}))
    env.router.post(WORK_ITEMS_URL).mock(return_value=httpx.Response(202, json={"success": True}))
    await _call(env, "register", _register_body())

    response = await _call(env, "remove", {**BILLING, "environment": None})

    assert response.status_code == 200
    assert _code(await _submit(env, BILLING)) == "repository_not_allowed"
    # registering it again allows it again
    await _call(env, "register", _register_body())
    assert (await _submit(env, BILLING)).status_code == 202


async def test_a_repository_from_the_file_can_be_removed_too(env: Env) -> None:
    env.router.post(REMOVE_URL).mock(return_value=_ok())
    shop = {"host": "github", "owner": "acme", "name": "shop"}
    env.router.post(WORK_ITEMS_URL).mock(return_value=httpx.Response(202, json={"success": True}))
    assert (await _submit(env, shop)).status_code == 202

    await _call(env, "remove", {**shop, "environment": None})

    assert _code(await _submit(env, shop)) == "repository_not_allowed"


@pytest.mark.usefixtures("no_operator_file")
async def test_remove_of_an_environment_leaves_the_allow_list_alone(env: Env) -> None:
    env.router.post(REGISTER_URL).mock(return_value=_ok())
    env.router.post(REMOVE_URL).mock(return_value=_ok())
    env.router.post(WORK_ITEMS_URL).mock(return_value=httpx.Response(202, json={"success": True}))
    await _call(env, "register", _register_body())

    await _call(env, "remove", {**BILLING, "environment": "production"})

    assert (await _submit(env, BILLING)).status_code == 202


async def test_remove_of_a_repository_the_service_does_not_know_still_clears_the_allow_list(env: Env) -> None:
    env.router.post(REMOVE_URL).mock(
        return_value=httpx.Response(404, json={"success": False, "data": None, "error": {"code": "not_found"}})
    )
    shop = {"host": "github", "owner": "acme", "name": "shop"}

    response = await _call(env, "remove", {**shop, "environment": None})

    assert response.status_code == 404
    assert await env.redis.smembers(f"allow:removed:{AEGIS_ID}") == {b"github/acme/shop"}


async def test_check_is_forwarded_and_changes_nothing(env: Env) -> None:
    upstream = env.router.post(CHECK_URL).mock(return_value=_ok({"ok": True, "checks": []}))
    request = {**BILLING, "host_url": None, "base_branch": "main"}

    response = await _call(env, "check", request)

    assert response.json()["data"] == {"ok": True, "checks": []}
    assert json.loads(upstream.calls.last.request.content) == request
    assert await env.redis.keys("allow:*") == []


@pytest.mark.parametrize("action", ["register", "check", "remove"])
async def test_the_calls_need_the_aegis_token(env: Env, action: str) -> None:
    upstream = env.router.post(f"{SDLC_BASE}/v1/repositories/{action}").mock(return_value=httpx.Response(200, json={}))
    body = json.dumps(_register_body()).encode()

    anonymous = await env.client.post(f"/v1/repositories/{action}", content=body)
    from_sdlc = await env.client.post(f"/v1/repositories/{action}", content=body, headers=env.sdlc_headers(body))

    assert (anonymous.status_code, _code(anonymous)) == (401, "malformed")
    assert (from_sdlc.status_code, _code(from_sdlc)) == (401, "wrong_issuer")
    assert upstream.call_count == 0


async def test_other_methods_and_paths_are_not_routed(env: Env) -> None:
    response = await env.client.get("/v1/repositories/check", headers=env.aegis_headers())
    other = await env.client.post("/v1/repositories/other", headers=env.aegis_headers())

    assert (response.status_code, other.status_code) == (405, 404)


@pytest.mark.usefixtures("no_operator_file")
async def test_the_allow_list_is_kept_per_client(env: Env) -> None:
    env.router.post(REGISTER_URL).mock(return_value=_ok())
    await _call(env, "register", _register_body())

    assert await env.redis.exists("allow:added:someone-else") == 0
    assert await env.redis.exists(f"allow:added:{AEGIS_ID}") == 1


@pytest.mark.usefixtures("no_operator_file")
async def test_register_says_when_the_allow_list_cannot_be_saved(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env.router.post(REGISTER_URL).mock(return_value=_ok())

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise ConnectionError("redis is down")

    monkeypatch.setattr(env.redis, "pipeline", broken)

    response = await _call(env, "register", _register_body())

    assert (response.status_code, _code(response)) == (503, "allow_list_unavailable")


async def test_work_items_say_when_the_allow_list_cannot_be_read(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(*args: Any, **kwargs: Any) -> Any:
        raise ConnectionError("redis is down")

    monkeypatch.setattr(env.redis, "smembers", broken)

    response = await _submit(env, {"host": "github", "owner": "acme", "name": "shop"})

    assert (response.status_code, _code(response)) == (503, "allow_list_unavailable")


async def test_with_a_file_a_register_outside_it_is_refused_before_the_service_is_called(env: Env) -> None:
    upstream = env.router.post(REGISTER_URL).mock(return_value=_ok({"registered": True}))

    response = await _call(env, "register", _register_body())  # the file lists acme/shop only

    assert (response.status_code, _code(response)) == (403, "repository_not_permitted_by_operator")
    assert upstream.call_count == 0
    assert await env.redis.keys("allow:*") == []
    assert _code(await _submit(env, BILLING)) == "repository_not_allowed"


async def test_with_a_file_a_register_of_a_listed_repository_works_and_puts_back_a_removed_one(env: Env) -> None:
    env.router.post(REGISTER_URL).mock(return_value=_ok())
    env.router.post(REMOVE_URL).mock(return_value=_ok())
    env.router.post(WORK_ITEMS_URL).mock(return_value=httpx.Response(202, json={"success": True}))
    shop = {"host": "github", "owner": "Acme", "name": "Shop"}
    await _call(env, "remove", {**shop, "environment": None})
    assert _code(await _submit(env, shop)) == "repository_not_allowed"

    response = await _call(env, "register", _register_body(**shop))

    assert response.status_code == 200
    assert (await _submit(env, shop)).status_code == 202


async def test_a_repository_added_before_the_file_was_set_does_not_count(env: Env) -> None:
    await env.redis.sadd(f"allow:added:{AEGIS_ID}", "github/acme/billing")

    assert _code(await _submit(env, BILLING)) == "repository_not_allowed"


async def test_an_unreadable_file_permits_no_register(env: Env, repositories_file: Path) -> None:
    repositories_file.write_text("{not json", encoding="utf-8")
    upstream = env.router.post(REGISTER_URL).mock(return_value=_ok())

    response = await _call(env, "register", _register_body())

    assert (response.status_code, _code(response)) == (403, "repository_not_permitted_by_operator")
    assert upstream.call_count == 0
