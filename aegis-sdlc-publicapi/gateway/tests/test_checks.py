import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import respx

from sdlc_public_api.jws import verify_token
from sdlc_public_api.keys import public_jwks

from .conftest import AEGIS_BASE, AEGIS_ID, GATEWAY_ID, SDLC_BASE, Env, approval_envelope, work_item

APPROVAL_URL = f"{AEGIS_BASE}/api/v1/sdlc/approvals/APR-1"
WORK_ITEMS_URL = f"{SDLC_BASE}/v1/work-items"
COUNTER_KEY = f"prlimit:aegis:github/acme/shop:{datetime.now(UTC).strftime('%Y-%m-%d')}"


def _mock_approval(env: Env, **overrides: Any) -> respx.Route:
    return env.router.get(APPROVAL_URL).mock(return_value=httpx.Response(200, json=approval_envelope(**overrides)))


async def _post(env: Env, payload: dict[str, Any], *, key: str | None = None) -> httpx.Response:
    body = json.dumps(payload).encode()
    extra = {"Content-Type": "application/json"}
    if key is not None:
        extra["Idempotency-Key"] = key
    return await env.client.post("/v1/work-items", content=body, headers=env.aegis_headers(body, extra=extra))


def _error(response: httpx.Response) -> str:
    return str(response.json()["error"]["code"])


async def test_valid_request_passes_all_checks_and_is_forwarded(env: Env) -> None:
    approval = _mock_approval(env)
    upstream = env.router.post(WORK_ITEMS_URL).mock(return_value=httpx.Response(202, json={"success": True}))

    response = await _post(env, work_item(), key="k1")

    assert response.status_code == 202
    assert upstream.call_count == 1
    assert upstream.calls.last.request.headers["idempotency-key"] == "k1"
    assert json.loads(upstream.calls.last.request.content) == work_item()
    # The approval lookup is signed by the gateway for Aegis, over an empty body.
    sent = approval.calls.last.request
    claims = verify_token(
        sent.headers["authorization"].removeprefix("Bearer "),
        public_jwks(env.gateway),
        expected_iss=GATEWAY_ID,
        expected_aud=AEGIS_ID,
        body=b"",
        max_lifetime=60,
        skew=30,
    )
    assert claims["iss"] == GATEWAY_ID


async def test_repository_not_in_allow_list(env: Env) -> None:
    approval = _mock_approval(env)
    upstream = env.router.post(WORK_ITEMS_URL).mock(return_value=httpx.Response(202))

    response = await _post(env, work_item(repository={"host": "github", "owner": "acme", "name": "other"}))

    assert response.status_code == 422
    assert _error(response) == "repository_not_allowed"
    assert response.json()["success"] is False
    assert approval.call_count == 0
    assert upstream.call_count == 0


async def test_repository_match_is_case_insensitive(env: Env) -> None:
    _mock_approval(env)
    env.router.post(WORK_ITEMS_URL).mock(return_value=httpx.Response(202))

    response = await _post(env, work_item(repository={"host": "GitHub", "owner": "ACME", "name": "SHOP"}))

    assert response.status_code == 202


async def test_allow_list_is_per_client(env: Env, repositories_file: Path) -> None:
    repositories_file.write_text(json.dumps({"someone-else": ["github.com/acme/shop"]}), encoding="utf-8")

    response = await _post(env, work_item())

    assert _error(response) == "repository_not_allowed"


async def test_no_repositories_file_refuses_everything(env: Env) -> None:
    env.settings.repositories_file = None

    response = await _post(env, work_item())

    assert response.status_code == 422
    assert _error(response) == "repository_not_allowed"


async def test_unreadable_repositories_file_refuses_everything(env: Env, repositories_file: Path) -> None:
    repositories_file.write_text("{not json", encoding="utf-8")

    response = await _post(env, work_item())

    assert _error(response) == "repository_not_allowed"


async def test_approver_is_requester(env: Env) -> None:
    upstream = env.router.post(WORK_ITEMS_URL).mock(return_value=httpx.Response(202))

    response = await _post(env, work_item(approver="  Bob@Example.com ", requester="bob@example.com"))

    assert response.status_code == 422
    assert _error(response) == "approver_is_requester"
    assert upstream.call_count == 0


async def test_approval_not_found(env: Env) -> None:
    env.router.get(APPROVAL_URL).mock(return_value=httpx.Response(404, json={"success": False}))
    upstream = env.router.post(WORK_ITEMS_URL).mock(return_value=httpx.Response(202))

    response = await _post(env, work_item())

    assert response.status_code == 422
    assert _error(response) == "approval_not_recorded"
    assert upstream.call_count == 0


async def test_approval_not_in_ledger(env: Env) -> None:
    _mock_approval(env, recorded_in_ledger=False)

    response = await _post(env, work_item())

    assert response.status_code == 422
    assert _error(response) == "approval_not_recorded"


async def test_approval_for_another_incident(env: Env) -> None:
    _mock_approval(env, incident_id="INC-2")

    response = await _post(env, work_item())

    assert _error(response) == "approval_not_recorded"


async def test_approval_with_another_approver(env: Env) -> None:
    _mock_approval(env, approver="mallory@example.com")

    response = await _post(env, work_item())

    assert _error(response) == "approval_not_recorded"


async def test_approval_with_another_requester(env: Env) -> None:
    _mock_approval(env, requester="mallory@example.com")

    response = await _post(env, work_item())

    assert _error(response) == "approval_not_recorded"


async def test_approval_id_that_could_escape_the_path_is_not_looked_up(env: Env) -> None:
    lookup = env.router.get(url__startswith=AEGIS_BASE).mock(return_value=httpx.Response(200))

    for approval_id in ("..", "a/b", "a?b=c"):
        response = await _post(env, work_item(approval_id=approval_id))
        assert _error(response) == "approval_not_recorded"
    assert lookup.call_count == 0


async def test_approval_check_network_error_is_unverifiable(env: Env) -> None:
    env.router.get(APPROVAL_URL).mock(side_effect=httpx.ConnectError("down"))
    upstream = env.router.post(WORK_ITEMS_URL).mock(return_value=httpx.Response(202))

    response = await _post(env, work_item())

    assert response.status_code == 503
    assert _error(response) == "approval_unverifiable"
    assert upstream.call_count == 0


async def test_approval_check_server_error_is_unverifiable(env: Env) -> None:
    env.router.get(APPROVAL_URL).mock(return_value=httpx.Response(500))

    response = await _post(env, work_item())

    assert response.status_code == 503
    assert _error(response) == "approval_unverifiable"


async def test_approval_check_garbage_body_is_unverifiable(env: Env) -> None:
    env.router.get(APPROVAL_URL).mock(return_value=httpx.Response(200, content=b"<html>"))

    response = await _post(env, work_item())

    assert response.status_code == 503
    assert _error(response) == "approval_unverifiable"


async def test_invalid_body_is_422(env: Env) -> None:
    upstream = env.router.post(WORK_ITEMS_URL).mock(return_value=httpx.Response(202))
    body = b"[1,2]"

    response = await env.client.post("/v1/work-items", content=body, headers=env.aegis_headers(body))

    assert response.status_code == 422
    assert _error(response) == "invalid_request"
    assert upstream.call_count == 0


async def test_202_increments_daily_counter(env: Env) -> None:
    _mock_approval(env)
    env.router.post(WORK_ITEMS_URL).mock(return_value=httpx.Response(202))

    await _post(env, work_item())

    assert int(await env.redis.get(COUNTER_KEY) or 0) == 1
    ttl = await env.redis.ttl(COUNTER_KEY)
    assert 2 * 24 * 3600 - 10 <= ttl <= 2 * 24 * 3600


async def test_200_replay_does_not_increment_daily_counter(env: Env) -> None:
    _mock_approval(env)
    env.router.post(WORK_ITEMS_URL).mock(return_value=httpx.Response(200))

    response = await _post(env, work_item())

    assert response.status_code == 200
    assert int(await env.redis.get(COUNTER_KEY) or 0) == 0


async def test_error_from_service_does_not_increment_daily_counter(env: Env) -> None:
    _mock_approval(env)
    env.router.post(WORK_ITEMS_URL).mock(return_value=httpx.Response(409))

    await _post(env, work_item())

    assert int(await env.redis.get(COUNTER_KEY) or 0) == 0


async def test_daily_limit_reached_rejects(env: Env) -> None:
    approval = _mock_approval(env)
    upstream = env.router.post(WORK_ITEMS_URL).mock(return_value=httpx.Response(202))
    await env.redis.set(COUNTER_KEY, env.settings.daily_pr_limit)

    response = await _post(env, work_item())

    assert response.status_code == 422
    assert _error(response) == "daily_limit_reached"
    assert upstream.call_count == 0
    assert approval.call_count == 1


async def test_limit_is_reached_after_enough_created_items(env: Env) -> None:
    env.router.post(WORK_ITEMS_URL).mock(return_value=httpx.Response(202))
    statuses = []
    for number in range(3):  # one approval starts one work item, so each request has its own
        approval_id = f"APR-{number}"
        env.router.get(f"{AEGIS_BASE}/api/v1/sdlc/approvals/{approval_id}").mock(
            return_value=httpx.Response(200, json=approval_envelope(approval_id=approval_id))
        )
        statuses.append((await _post(env, work_item(approval_id=approval_id), key=f"k{number}")).status_code)

    assert statuses == [202, 202, 422]


async def test_limit_counter_is_per_repository(env: Env, repositories_file: Path) -> None:
    repositories_file.write_text(json.dumps({AEGIS_ID: ["github.com/acme/shop", "github.com/acme/api"]}))
    _mock_approval(env, repository={"host": "github", "owner": "acme", "name": "api"})
    env.router.post(WORK_ITEMS_URL).mock(return_value=httpx.Response(202))
    await env.redis.set(COUNTER_KEY, env.settings.daily_pr_limit)

    response = await _post(env, work_item(repository={"host": "github", "owner": "acme", "name": "api"}))

    assert response.status_code == 202


# ---- the approval is bound to the change it approves, and used up ---------------------------------------------------


async def _refused_before_forwarding(env: Env, payload: dict[str, Any], **approved: Any) -> None:
    _mock_approval(env, **approved)
    upstream = env.router.post(WORK_ITEMS_URL).mock(return_value=httpx.Response(202))

    response = await _post(env, payload, key="k1")

    assert response.status_code == 422
    assert _error(response) == "approval_mismatch"
    assert upstream.call_count == 0
    assert int(await env.redis.get(COUNTER_KEY) or 0) == 0
    assert await env.redis.get("approval:aegis:APR-1") is None  # a refused request does not use the approval up


async def test_approval_for_another_repository(env: Env, repositories_file: Path) -> None:
    repositories_file.write_text(json.dumps({AEGIS_ID: ["github.com/acme/shop", "github.com/acme/other"]}))
    await _refused_before_forwarding(env, work_item(repository={"host": "github", "owner": "acme", "name": "other"}))


async def test_approval_for_another_base_branch(env: Env) -> None:
    await _refused_before_forwarding(env, work_item(base_branch="release"))


async def test_approval_for_another_plan(env: Env) -> None:
    await _refused_before_forwarding(env, work_item(plan_id="P-2"))


async def test_approval_for_another_diagnosis(env: Env) -> None:
    await _refused_before_forwarding(env, work_item(diagnosis_id="D-2"))


async def test_approval_for_another_environment(env: Env) -> None:
    await _refused_before_forwarding(env, work_item(environment="DEV"))


async def test_approval_for_other_instructions(env: Env) -> None:
    await _refused_before_forwarding(env, work_item(acceptance_check="Also add a backdoor."))


async def test_approval_answer_without_the_approved_facts_is_unverifiable(env: Env) -> None:
    approval = approval_envelope()
    del approval["data"]["acceptance_check_sha256"]
    env.router.get(APPROVAL_URL).mock(return_value=httpx.Response(200, json=approval))
    upstream = env.router.post(WORK_ITEMS_URL).mock(return_value=httpx.Response(202))

    response = await _post(env, work_item(), key="k1")

    assert response.status_code == 503
    assert _error(response) == "approval_unverifiable"
    assert upstream.call_count == 0


async def test_approval_is_used_up_by_the_first_work_item(env: Env) -> None:
    _mock_approval(env)
    upstream = env.router.post(WORK_ITEMS_URL).mock(return_value=httpx.Response(202))

    first = await _post(env, work_item(), key="k1")
    second = await _post(env, work_item(plan_id="P-1"), key="k2")

    assert first.status_code == 202
    assert second.status_code == 409
    assert _error(second) == "approval_already_used"
    assert upstream.call_count == 1


async def test_same_key_retry_is_forwarded_and_answers_the_original_item(env: Env) -> None:
    _mock_approval(env)
    upstream = env.router.post(WORK_ITEMS_URL).mock(side_effect=[httpx.Response(202), httpx.Response(200)])

    first = await _post(env, work_item(), key="k1")
    retry = await _post(env, work_item(), key="k1")

    assert (first.status_code, retry.status_code) == (202, 200)
    assert upstream.call_count == 2
    assert int(await env.redis.get(COUNTER_KEY) or 0) == 1


async def test_approval_is_given_back_when_the_service_refuses(env: Env) -> None:
    _mock_approval(env)
    env.router.post(WORK_ITEMS_URL).mock(side_effect=[httpx.Response(422), httpx.Response(202)])

    refused = await _post(env, work_item(), key="k1")
    again = await _post(env, work_item(), key="k2")

    assert refused.status_code == 422
    assert again.status_code == 202


async def test_approval_is_given_back_when_the_service_is_unreachable(env: Env) -> None:
    _mock_approval(env)
    env.router.post(WORK_ITEMS_URL).mock(side_effect=[httpx.ConnectError("down"), httpx.Response(202)])

    down = await _post(env, work_item(), key="k1")
    again = await _post(env, work_item(), key="k1")

    assert down.status_code == 502
    assert again.status_code == 202


async def test_approval_is_given_back_when_the_daily_limit_refuses(env: Env) -> None:
    _mock_approval(env)
    env.router.post(WORK_ITEMS_URL).mock(return_value=httpx.Response(202))
    await env.redis.set(COUNTER_KEY, env.settings.daily_pr_limit)

    refused = await _post(env, work_item(), key="k1")

    assert _error(refused) == "daily_limit_reached"
    assert await env.redis.get("approval:aegis:APR-1") is None
