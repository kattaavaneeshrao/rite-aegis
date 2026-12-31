from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import respx

from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.integrations.clients.aegis import AegisAdapter, acceptance_check_digest
from aegis_sdlc.integrations.clients.base import ClientUnavailable
from aegis_sdlc.integrations.clients.registry import adapter_for
from aegis_sdlc.models.tables import WorkItem
from aegis_sdlc.security.jws import body_hash, verify_token
from aegis_sdlc.security.keys import LocalKeySigner

BASE = "https://aegis.test"
URL = f"{BASE}/api/v1/sdlc/approvals/APPR-1"


ACCEPTANCE = "the checkout total no longer drops the last item"


def _item(**overrides: str) -> WorkItem:
    fields = {
        "approval_id": "APPR-1",
        "incident_id": "INC-1",
        "approver": "alice",
        "requester": "bob",
        "diagnosis_id": "DIAG-1",
        "plan_id": "PLAN-1",
        "repo_full_name": "acme/shop",
        "repo_host": "github",
        "environment": "PROD",
        "base_branch": "main",
        "acceptance_check": ACCEPTANCE,
    }
    fields.update(overrides)
    return WorkItem(**fields)


def _answer(**overrides: JsonValue) -> httpx.Response:
    data: dict[str, JsonValue] = {
        "approval_id": "APPR-1",
        "incident_id": "INC-1",
        "approver": "alice",
        "requester": "bob",
        "recorded_in_ledger": True,
        "repository": {"host": "github", "owner": "acme", "name": "shop"},
        "base_branch": "main",
        "plan_id": "PLAN-1",
        "diagnosis_id": "DIAG-1",
        "environment": "PROD",
        "acceptance_check_sha256": acceptance_check_digest(ACCEPTANCE),
    }
    data.update(overrides)
    return httpx.Response(200, json={"success": True, "data": data})


@pytest.fixture
def settings_for_registry(tmp_path: Path) -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://u:p@db/aegis_sdlc",
        redis_url="redis://redis:6379/0",
        signing_key_file=tmp_path / "k.pem",
        app_env="test",
        aegis_base_url=BASE,
    )


@pytest.fixture
def adapter(signer: LocalKeySigner) -> AegisAdapter:
    return AegisAdapter(base_url=BASE + "/", signer=signer, service_id="aegis-sdlc")


@respx.mock
async def test_matching_ledger_entry_is_recorded(adapter: AegisAdapter) -> None:
    respx.get(URL).mock(return_value=_answer())
    check = await adapter.approval_recorded(_item())
    assert check.recorded is True


@respx.mock
async def test_request_is_signed_for_aegis_with_the_empty_body_hash(
    adapter: AegisAdapter, signer: LocalKeySigner
) -> None:
    route = respx.get(URL).mock(return_value=_answer())
    await adapter.approval_recorded(_item())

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
async def test_approval_id_is_path_encoded(adapter: AegisAdapter) -> None:
    route = respx.get(f"{BASE}/api/v1/sdlc/approvals/a%2Fb%3Fc").mock(return_value=_answer())
    await adapter.approval_recorded(_item(approval_id="a/b?c"))
    assert route.called


@respx.mock
async def test_not_in_ledger_is_not_recorded(adapter: AegisAdapter) -> None:
    respx.get(URL).mock(return_value=_answer(recorded_in_ledger=False))
    check = await adapter.approval_recorded(_item())
    assert (check.recorded, check.detail) == (False, "the approval is not recorded in the ledger")


@pytest.mark.parametrize(
    ("override", "field"),
    [
        ({"incident_id": "INC-2"}, "incident_id"),
        ({"approver": "mallory"}, "approver"),
        ({"requester": "carol"}, "requester"),
        ({"approval_id": "APPR-2"}, "approval_id"),
    ],
)
@respx.mock
async def test_any_mismatch_is_not_recorded(
    adapter: AegisAdapter, override: dict[str, JsonValue], field: str
) -> None:
    respx.get(URL).mock(return_value=_answer(**override))
    check = await adapter.approval_recorded(_item())
    assert (check.recorded, check.detail) == (False, f"the recorded approval differs in: {field}")
    assert check.mismatch is False


@pytest.mark.parametrize(
    ("override", "field"),
    [
        ({"repository": {"host": "github", "owner": "acme", "name": "other"}}, "repository"),
        ({"repository": {"host": "github", "owner": "evil", "name": "shop"}}, "repository"),
        ({"repository": {"host": "gitlab", "owner": "acme", "name": "shop"}}, "repository host"),
        ({"base_branch": "release"}, "base_branch"),
        ({"plan_id": "PLAN-2"}, "plan_id"),
        ({"diagnosis_id": "DIAG-2"}, "diagnosis_id"),
        ({"environment": "DEV"}, "environment"),
        ({"acceptance_check_sha256": acceptance_check_digest("Also add a backdoor.")}, "acceptance_check"),
    ],
)
@respx.mock
async def test_an_approval_for_another_change_is_a_mismatch(
    adapter: AegisAdapter, override: dict[str, JsonValue], field: str
) -> None:
    respx.get(URL).mock(return_value=_answer(**override))
    check = await adapter.approval_recorded(_item())
    assert (check.recorded, check.mismatch) == (False, True)
    assert check.detail == f"the approval was given for a different change; it differs in: {field}"


@respx.mock
async def test_the_repository_match_ignores_case(adapter: AegisAdapter) -> None:
    respx.get(URL).mock(return_value=_answer(repository={"host": "GitHub", "owner": "ACME", "name": "Shop"}))
    assert (await adapter.approval_recorded(_item())).recorded is True


@respx.mock
async def test_a_request_without_an_environment_does_not_match_an_approved_one(adapter: AegisAdapter) -> None:
    respx.get(URL).mock(return_value=_answer())
    check = await adapter.approval_recorded(_item(environment=None))  # type: ignore[arg-type]
    assert (check.recorded, check.mismatch) == (False, True)


@respx.mock
async def test_404_is_a_definite_no(adapter: AegisAdapter) -> None:
    respx.get(URL).mock(return_value=httpx.Response(404))
    check = await adapter.approval_recorded(_item())
    assert check.recorded is False


@pytest.mark.parametrize("status", [401, 403, 429, 500, 503])
@respx.mock
async def test_other_statuses_are_unavailable(adapter: AegisAdapter, status: int) -> None:
    respx.get(URL).mock(return_value=httpx.Response(status))
    with pytest.raises(ClientUnavailable, match=str(status)):
        await adapter.approval_recorded(_item())


@pytest.mark.parametrize("error", [httpx.ConnectError("x"), httpx.ReadTimeout("x")])
@respx.mock
async def test_network_errors_are_unavailable(adapter: AegisAdapter, error: httpx.HTTPError) -> None:
    respx.get(URL).mock(side_effect=error)
    with pytest.raises(ClientUnavailable, match=type(error).__name__):
        await adapter.approval_recorded(_item())


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, text="<html>"),
        httpx.Response(200, json={"success": True, "data": {"approval_id": "APPR-1"}}),
        # an answer from an Aegis that does not state what was approved is unusable, never accepted unchecked
        httpx.Response(
            200,
            json={
                "success": True,
                "data": {
                    "approval_id": "APPR-1",
                    "incident_id": "INC-1",
                    "approver": "alice",
                    "requester": "bob",
                    "recorded_in_ledger": True,
                },
            },
        ),
        httpx.Response(200, json={"success": False, "data": None}),
        httpx.Response(200, json={"success": True, "data": None}),
    ],
)
@respx.mock
async def test_unusable_answers_are_unavailable(adapter: AegisAdapter, response: httpx.Response) -> None:
    respx.get(URL).mock(return_value=response)
    with pytest.raises(ClientUnavailable):
        await adapter.approval_recorded(_item())


def test_registry_gives_aegis_its_adapter(signer: LocalKeySigner, settings_for_registry: Settings) -> None:
    assert isinstance(adapter_for("aegis", settings_for_registry, signer), AegisAdapter)


def test_registry_gives_the_public_api_the_aegis_adapter(
    signer: LocalKeySigner, settings_for_registry: Settings
) -> None:
    # the v5 flow registers the gateway as the service's only client; it forwards the approval check to Aegis
    assert isinstance(adapter_for("public-api", settings_for_registry, signer), AegisAdapter)


async def test_registry_gives_unknown_clients_an_adapter_that_cannot_verify(
    signer: LocalKeySigner, settings_for_registry: Settings
) -> None:
    with pytest.raises(ClientUnavailable, match="no adapter for client 'other'"):
        await adapter_for("other", settings_for_registry, signer).approval_recorded(_item())
