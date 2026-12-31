"""`POST /v1/work-items/{id}/revert`: a revert pull request for the merged fix; never merged here."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

import httpx
import pytest
from fastapi import FastAPI

from aegis_sdlc.core.domain import Stage, WorkItemStatus
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.integrations.code_hosts.github_api import GitHubError, PullInfo
from aegis_sdlc.integrations.code_hosts.port import PublishRefused
from aegis_sdlc.integrations.code_hosts.provider import CodeHost, CodeHosts
from aegis_sdlc.main import create_app
from aegis_sdlc.pipeline.outcomes import Failed, NotDeployed, PrMerged
from aegis_sdlc.repositories import clients as clients_repo
from aegis_sdlc.schemas.event_data import RevertOpenedData
from aegis_sdlc.security.keys import LocalKeySigner
from tests.fakes.harness import Harness
from tests.support import CLIENT_ID, auth_headers, to_bytes

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("verified_step_log")]


@dataclass
class FakeHost:
    """The part of a code host the revert uses; records what it was asked."""

    provider: str = "github"
    refuse: str | None = None
    fail: bool = False
    calls: list[tuple[str, str, int, str, str]] = field(default_factory=list)

    async def revert_pull(
        self, owner: str, repo: str, number: int, *, title: str, body: str, draft: bool
    ) -> PullInfo:
        self.calls.append((owner, repo, number, title, body))
        assert draft is False
        if self.refuse:
            raise PublishRefused(self.refuse, "the host says no")
        if self.fail:
            raise GitHubError(502, "bad gateway")
        return PullInfo(
            number=99,
            url="https://github.com/acme/shop/pull/99",
            state="open",
            merged=False,
            merged_by=None,
            head_sha="c" * 40,
            head_ref="revert-5",
            head_repo="acme/shop",
            base_ref="main",
            draft=False,
        )


class FakeHosts(CodeHosts):
    def __init__(self, harness: Harness, host: FakeHost) -> None:
        super().__init__(harness.settings)
        self.host = host

    def code_host(self, provider: str, host_url: str | None = None) -> CodeHost | None:
        return self.host  # type: ignore[return-value]


@pytest.fixture
def host() -> FakeHost:
    return FakeHost()


@pytest.fixture
async def http(harness: Harness, host: FakeHost) -> AsyncIterator[httpx.AsyncClient]:
    app: FastAPI = create_app(harness.settings, harness.dispatcher)
    app.state.code_hosts = FakeHosts(harness, host)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield client
    finally:
        await app.state.engine.dispose()


async def _revert(
    http: httpx.AsyncClient,
    signer: LocalKeySigner,
    item_id: uuid.UUID,
    payload: dict[str, JsonValue] | None = None,
) -> httpx.Response:
    body = to_bytes(payload or {"by": "alice", "reason": "Post QA failed on the fix"})
    return await http.post(
        f"/v1/work-items/{item_id}/revert", content=body, headers=auth_headers(signer, body)
    )


async def _merged(harness: Harness) -> uuid.UUID:
    """An item whose pull request a person merged, left in `MERGED` (the deployment check has not run)."""
    item_id = await harness.accept()
    await harness.drain()
    await harness.apply(item_id, PrMerged(by="bob"))
    await harness.wake()
    assert (await harness.item(item_id)).status == WorkItemStatus.MERGED
    return item_id


async def test_a_merged_item_gets_a_revert_pull_request_and_keeps_its_status(
    harness: Harness, http: httpx.AsyncClient, aegis_signer: LocalKeySigner, host: FakeHost
) -> None:
    item_id = await _merged(harness)
    pr_number = (await harness.item(item_id)).pr_number

    response = await _revert(http, aegis_signer, item_id)

    assert response.status_code == 202
    data = response.json()["data"]
    assert data["status"] == "MERGED"
    assert data["summary"]["revert"]["pr_url"] == "https://github.com/acme/shop/pull/99"
    assert data["summary"]["revert"]["pr_number"] == 99
    assert (data["summary"]["revert"]["by"], data["summary"]["revert"]["reason"]) == (
        "alice",
        "Post QA failed on the fix",
    )
    assert [(c[0], c[1], c[2]) for c in host.calls] == [("acme", "shop", pr_number)]
    assert "Post QA failed on the fix" in host.calls[0][4]
    events = await harness.events(item_id)
    assert events[-1] == (
        "revert_opened",
        {"pr_url": "https://github.com/acme/shop/pull/99", "pr_number": 99},
    )
    assert RevertOpenedData.model_validate(events[-1][1]).pr_number == 99
    assert "revert_opened" in await harness.decisions(item_id)


async def test_a_resolved_item_can_be_reverted(
    harness: Harness, http: httpx.AsyncClient, aegis_signer: LocalKeySigner, host: FakeHost
) -> None:
    item_id = await harness.accept()
    await harness.drain()
    await harness.signal(item_id, PrMerged(by="bob"))
    assert (await harness.item(item_id)).status == WorkItemStatus.RESOLVED

    response = await _revert(http, aegis_signer, item_id)

    assert (response.status_code, response.json()["data"]["status"]) == (202, "RESOLVED")


async def test_an_item_that_failed_after_the_merge_can_be_reverted(
    harness: Harness, http: httpx.AsyncClient, aegis_signer: LocalKeySigner, host: FakeHost
) -> None:
    harness.stages.script = {(Stage.DEPLOY_CHECKER, 1): NotDeployed(reason="the app never showed the commit")}
    item_id = await harness.accept()
    await harness.drain()
    await harness.signal(item_id, PrMerged(by="bob"))
    assert (await harness.item(item_id)).status == WorkItemStatus.FAILED

    response = await _revert(http, aegis_signer, item_id)

    assert (response.status_code, response.json()["data"]["status"]) == (202, "FAILED")


async def test_an_item_that_failed_before_any_merge_cannot_be_reverted(
    harness: Harness, http: httpx.AsyncClient, aegis_signer: LocalKeySigner, host: FakeHost
) -> None:
    harness.stages.script = {(Stage.PLANNER, 0): Failed(reason="the model gave up")}
    item_id = await harness.accept()
    await harness.drain()
    assert (await harness.item(item_id)).status == WorkItemStatus.FAILED

    response = await _revert(http, aegis_signer, item_id)

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "not_merged"
    assert host.calls == []


async def test_an_item_with_an_open_pull_request_cannot_be_reverted(
    harness: Harness, http: httpx.AsyncClient, aegis_signer: LocalKeySigner, host: FakeHost
) -> None:
    item_id = await harness.accept()
    await harness.drain()

    response = await _revert(http, aegis_signer, item_id)

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "not_merged"
    assert host.calls == []


async def test_a_second_revert_conflicts_and_opens_nothing(
    harness: Harness, http: httpx.AsyncClient, aegis_signer: LocalKeySigner, host: FakeHost
) -> None:
    item_id = await _merged(harness)
    assert (await _revert(http, aegis_signer, item_id)).status_code == 202

    second = await _revert(http, aegis_signer, item_id)

    assert second.status_code == 409
    assert second.json()["error"]["code"] == "revert_already_opened"
    assert len(host.calls) == 1


async def test_a_host_that_cannot_revert_answers_422_and_records_nothing(
    harness: Harness, http: httpx.AsyncClient, aegis_signer: LocalKeySigner, host: FakeHost
) -> None:
    host.refuse = "revert_not_supported"
    item_id = await _merged(harness)

    response = await _revert(http, aegis_signer, item_id)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "revert_not_supported"
    assert (await harness.item(item_id)).summary is None or "revert" not in (
        (await harness.item(item_id)).summary or {}
    )
    assert "revert_opened" not in [event_type for event_type, _ in await harness.events(item_id)]


async def test_a_failing_host_answers_502(
    harness: Harness, http: httpx.AsyncClient, aegis_signer: LocalKeySigner, host: FakeHost
) -> None:
    host.fail = True
    item_id = await _merged(harness)

    response = await _revert(http, aegis_signer, item_id)

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "code_host_error"


async def test_another_clients_item_is_not_found(
    harness: Harness, http: httpx.AsyncClient, aegis_signer: LocalKeySigner, host: FakeHost
) -> None:
    response = await _revert(http, aegis_signer, uuid.uuid4())

    assert response.status_code == 404
    assert host.calls == []


async def test_the_request_needs_a_reason(
    harness: Harness, http: httpx.AsyncClient, aegis_signer: LocalKeySigner, host: FakeHost
) -> None:
    item_id = await _merged(harness)

    response = await _revert(http, aegis_signer, item_id, {"by": "alice"})

    assert response.status_code == 422
    assert host.calls == []


async def test_a_repository_no_longer_allowed_gets_no_revert(
    harness: Harness, http: httpx.AsyncClient, aegis_signer: LocalKeySigner, host: FakeHost
) -> None:
    item_id = await _merged(harness)
    async with harness.factory() as session, session.begin():
        assert await clients_repo.disallow_repository(session, client_id=CLIENT_ID, owner="acme", name="shop")

    response = await _revert(http, aegis_signer, item_id)

    assert (response.status_code, response.json()["error"]["code"]) == (409, "repository_not_allowed")
    assert host.calls == []
