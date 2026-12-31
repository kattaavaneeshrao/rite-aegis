"""The Bitbucket and Azure DevOps publish flow (`RestMergeRequests`): protection, push, open or update, refusals.

No network and no sandbox: each provider is a tiny mocked host behind the real client.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import async_sessionmaker

from aegis_sdlc.core.config import Settings
from aegis_sdlc.integrations.code_hosts.azure_api import AzureDevOpsApi, split_azure
from aegis_sdlc.integrations.code_hosts.bitbucket_api import BitbucketApi, split_bitbucket
from aegis_sdlc.integrations.code_hosts.github_api import GitHubError
from aegis_sdlc.integrations.code_hosts.port import MergeRequestSpec, PublishRefused
from aegis_sdlc.integrations.code_hosts.rest_publisher import PullRequestApi, RestMergeRequests
from aegis_sdlc.repositories import workspaces as workspaces_repo
from aegis_sdlc.sandbox.client import SandboxError
from aegis_sdlc.sandbox.models import PushRequest, PushResult

TOKEN = "tok-PUBLISHSECRETTOKEN0123456789"
HEAD = "d" * 40
BASE = "e" * 40
ITEM = uuid.uuid4()
REPO_ID = "11111111-2222-3333-4444-555555555555"
Handler = Callable[[httpx.Request], httpx.Response]


class _Row:
    released_at = None
    base_commit = BASE


class FakeSandbox:
    def __init__(self, *, changed: bool = True, error: SandboxError | None = None) -> None:
        self.pushes: list[PushRequest] = []
        self.changed = changed
        self.error = error

    async def push(self, workspace_id: uuid.UUID, request: PushRequest) -> PushResult:
        if self.error is not None:
            raise self.error
        self.pushes.append(request)
        return PushResult(head_sha=HEAD, changed=self.changed)


@dataclass
class Mock:
    """A tiny code host: protection, at most one existing pull request, the head the host reports."""

    protected: bool = True
    existing: dict[str, Any] | None = None
    reported_head: str = HEAD
    calls: list[tuple[str, str]] = field(default_factory=list)
    bodies: dict[str, Any] = field(default_factory=dict)


# ---- Bitbucket ---------------------------------------------------------------------------------


def _bb_pr(mock: Mock, state: str = "OPEN") -> dict[str, Any]:
    return {
        "id": 3,
        "state": state,
        "links": {"html": {"href": "https://bitbucket.org/acme/shop/pull-requests/3"}},
        "source": {
            "branch": {"name": "aegis/inc-1"},
            "commit": {"hash": mock.reported_head},
            "repository": {"full_name": "acme/shop"},
        },
        "destination": {"branch": {"name": "main"}, "repository": {"full_name": "acme/shop"}},
    }


def _bitbucket(mock: Mock) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/2.0")
        mock.calls.append((request.method, path))
        if path.endswith("/branch-restrictions"):
            rules = (
                [{"kind": "push", "branch_match_kind": "glob", "pattern": "main"}] if mock.protected else []
            )
            return httpx.Response(200, json={"values": rules})
        if path == "/repositories/acme/shop":
            return httpx.Response(200, json={"slug": "shop"})
        if request.method == "GET" and path.endswith("/pullrequests"):
            return httpx.Response(200, json={"values": [mock.existing] if mock.existing else []})
        if request.method == "GET" and "/pullrequests/" in path:
            return httpx.Response(200, json=_bb_pr(mock))
        if request.method == "POST" and path.endswith("/pullrequests"):
            mock.bodies["create"] = json.loads(request.content)
            return httpx.Response(201, json=_bb_pr(mock))
        if request.method == "PUT":
            mock.bodies["update"] = json.loads(request.content)
            return httpx.Response(200, json=_bb_pr(mock))
        if request.method == "POST" and path.endswith("/comments"):
            mock.bodies["note"] = json.loads(request.content)["content"]["raw"]
            return httpx.Response(201, json={"id": 1})
        return httpx.Response(500)

    return handler


# ---- Azure DevOps ------------------------------------------------------------------------------


def _az_pr(mock: Mock, status: str = "active") -> dict[str, Any]:
    return {
        "pullRequestId": 3,
        "status": status,
        "sourceRefName": "refs/heads/aegis/inc-1",
        "targetRefName": "refs/heads/main",
        "lastMergeSourceCommit": {"commitId": mock.reported_head},
        "creationDate": "2026-11-12T10:00:00Z",
    }


def _azure(mock: Mock) -> Handler:
    git = "/acme/web/_apis/git/repositories/shop"

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        mock.calls.append((request.method, path))
        if path == git:
            return httpx.Response(200, json={"id": REPO_ID})
        if path == "/acme/web/_apis/policy/configurations":
            scope = [{"repositoryId": REPO_ID, "refName": "refs/heads/main", "matchKind": "Exact"}]
            policy = {"isEnabled": True, "isBlocking": True, "settings": {"scope": scope}}
            return httpx.Response(200, json={"value": [policy] if mock.protected else []})
        if request.method == "GET" and path == f"{git}/pullrequests":
            return httpx.Response(200, json={"value": [mock.existing] if mock.existing else []})
        if request.method == "GET" and "/pullrequests/" in path:
            return httpx.Response(200, json=_az_pr(mock))
        if request.method == "POST" and path == f"{git}/pullrequests":
            mock.bodies["create"] = json.loads(request.content)
            return httpx.Response(201, json=_az_pr(mock))
        if request.method == "PATCH":
            mock.bodies["update"] = json.loads(request.content)
            return httpx.Response(200, json=_az_pr(mock))
        if request.method == "POST" and path.endswith("/threads"):
            mock.bodies["note"] = json.loads(request.content)["comments"][0]["content"]
            return httpx.Response(200, json={"id": 1})
        return httpx.Response(500)

    return handler


@dataclass
class Provider:
    name: str
    repo: str
    url: str
    handler: Callable[[Mock], Handler]
    existing: Callable[[Mock, str], dict[str, Any]]
    supports_labels: bool


PROVIDERS = [
    Provider(
        "bitbucket",
        "acme/shop",
        "https://bitbucket.org/acme/shop",
        _bitbucket,
        lambda m, state: _bb_pr(m, state),
        False,
    ),
    Provider(
        "azure",
        "acme/web/shop",
        "https://dev.azure.com/acme/web/_git/shop",
        _azure,
        lambda m, state: _az_pr(m, state),
        True,
    ),
]
CLOSED = {"bitbucket": "DECLINED", "azure": "abandoned"}
OPEN = {"bitbucket": "OPEN", "azure": "active"}


def _settings(**extra: object) -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://u:p@localhost/db",
        redis_url="redis://localhost:6379/0",
        signing_key_file=Path("k.pem"),
        app_env="test",
        aegis_base_url="http://aegis.test",
        bitbucket_token=SecretStr(TOKEN),
        azure_devops_token=SecretStr(TOKEN),
        **extra,  # type: ignore[arg-type]
    )


def _spec(repo: str, **extra: object) -> MergeRequestSpec:
    fields: dict[str, object] = {
        "work_item_id": str(ITEM),
        "repo_full_name": repo,
        "base_branch": "main",
        "branch_name": "aegis/inc-1",
        "title": "Fix the thing",
        "commit_message": "Fix the thing",
        "body": "Details",
        "diff": "diff",
        "paths": ("a.py",),
        "incident_id": "INC-1",
    }
    return MergeRequestSpec(**{**fields, **extra})  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def _workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    async def get(session: object, work_item_id: uuid.UUID) -> _Row:
        return _Row()

    monkeypatch.setattr(workspaces_repo, "get", get)
    monkeypatch.setenv("SDLC_SANDBOX_GIT_HOSTS", "bitbucket.org,dev.azure.com")


def _host(
    provider: Provider, mock: Mock, sandbox: FakeSandbox, settings: Settings | None = None, **flags: bool
) -> RestMergeRequests:
    cfg = settings or _settings()
    transport = httpx.MockTransport(provider.handler(mock))
    api: PullRequestApi = (
        BitbucketApi(cfg, transport, environ={})
        if provider.name == "bitbucket"
        else AzureDevOpsApi(cfg, "https://dev.azure.com", transport, environ={})
    )
    return RestMergeRequests(
        cfg,
        api,
        sandbox,  # type: ignore[arg-type]
        async_sessionmaker(),
        split=split_bitbucket if provider.name == "bitbucket" else split_azure,
        require_protected_base=flags.get("require", True),
        draft=flags.get("draft", False),
    )


@pytest.fixture(params=PROVIDERS, ids=lambda p: p.name)
def provider(request: pytest.FixtureRequest) -> Provider:
    found: Provider = request.param
    return found


async def test_a_first_publish_pushes_to_the_host_url_and_opens_the_request(provider: Provider) -> None:
    mock, sandbox = Mock(), FakeSandbox()
    ref = await _host(provider, mock, sandbox).open_or_update(_spec(provider.repo, labels=("aegis-sdlc",)))
    assert (ref.branch, ref.number, ref.head_sha) == ("aegis/inc-1", 3, HEAD)
    push = sandbox.pushes[0]
    assert push.url == provider.url and push.token == TOKEN
    assert (push.base_commit, push.expected_remote_head, push.paths) == (BASE, None, ["a.py"])
    created = mock.bodies["create"]
    assert "INC-1" in created["description"] and created["description"].startswith("Details")
    if provider.supports_labels:
        assert created["labels"] == [{"name": "aegis-sdlc"}]
        assert "labels:" not in created["description"]
    else:
        assert created["description"].endswith("labels: aegis-sdlc")


async def test_the_protection_check_comes_before_the_push(provider: Provider) -> None:
    mock, sandbox = Mock(), FakeSandbox()
    await _host(provider, mock, sandbox).open_or_update(_spec(provider.repo))
    first = mock.calls[0][1]
    assert "branch-restrictions" in first or "policy/configurations" in first or first.endswith("/shop")


async def test_a_later_round_updates_the_open_request_and_leaves_a_note(provider: Provider) -> None:
    mock = Mock(existing=provider.existing(Mock(), OPEN[provider.name]))
    sandbox = FakeSandbox()
    spec = _spec(provider.repo, round=2, previous_head_sha="f" * 40, labels=("aegis-sdlc",))
    ref = await _host(provider, mock, sandbox).open_or_update(spec)
    assert ref.number == 3 and sandbox.pushes[0].expected_remote_head == "f" * 40
    assert "create" not in mock.bodies and "update" in mock.bodies
    assert "round 2" in mock.bodies["note"] and HEAD[:12] in mock.bodies["note"]
    # labels survive an update: a host without labels keeps them in the description
    if not provider.supports_labels:
        assert mock.bodies["update"]["description"].endswith("labels: aegis-sdlc")


async def test_an_unchanged_round_leaves_no_note(provider: Provider) -> None:
    mock = Mock(existing=provider.existing(Mock(), OPEN[provider.name]))
    await _host(provider, mock, FakeSandbox(changed=False)).open_or_update(_spec(provider.repo, round=2))
    assert "note" not in mock.bodies


async def test_an_unprotected_target_branch_is_refused_before_anything_is_pushed(provider: Provider) -> None:
    mock, sandbox = Mock(protected=False), FakeSandbox()
    with pytest.raises(PublishRefused) as raised:
        await _host(provider, mock, sandbox).open_or_update(_spec(provider.repo))
    assert raised.value.reason == "base_not_protected" and sandbox.pushes == []


async def test_protection_can_be_switched_off(provider: Provider) -> None:
    mock, sandbox = Mock(protected=False), FakeSandbox()
    await _host(provider, mock, sandbox, require=False).open_or_update(_spec(provider.repo))
    assert len(sandbox.pushes) == 1


async def test_a_closed_request_is_refused(provider: Provider) -> None:
    mock = Mock(existing=provider.existing(Mock(), CLOSED[provider.name]))
    with pytest.raises(PublishRefused) as raised:
        await _host(provider, mock, FakeSandbox()).open_or_update(_spec(provider.repo))
    assert raised.value.reason == "pull_request_closed"


async def test_a_branch_the_service_must_not_push_to_is_refused(provider: Provider) -> None:
    with pytest.raises(PublishRefused) as raised:
        await _host(provider, Mock(), FakeSandbox()).open_or_update(_spec(provider.repo, branch_name="main"))
    assert raised.value.reason == "branch_not_allowed"


async def test_a_sandbox_branch_moved_error_is_a_refusal_and_others_propagate(provider: Provider) -> None:
    moved = FakeSandbox(error=SandboxError("branch_moved", "the remote moved", 409))
    with pytest.raises(PublishRefused) as raised:
        await _host(provider, Mock(), moved).open_or_update(_spec(provider.repo))
    assert raised.value.reason == "branch_moved"
    down = FakeSandbox(error=SandboxError("push_failed", "no", 502))
    with pytest.raises(SandboxError):
        await _host(provider, Mock(), down).open_or_update(_spec(provider.repo))


async def test_a_missing_token_is_refused_without_calling_the_host(provider: Provider) -> None:
    mock = Mock()
    bare = Settings(
        database_url="postgresql+asyncpg://u:p@localhost/db",
        redis_url="redis://localhost:6379/0",
        signing_key_file=Path("k.pem"),
        app_env="test",
        aegis_base_url="http://aegis.test",
    )
    with pytest.raises(PublishRefused) as raised:
        await _host(provider, mock, FakeSandbox(), bare).open_or_update(_spec(provider.repo))
    assert raised.value.reason == "token_not_configured" and mock.calls == []


async def test_a_head_that_is_not_the_pushed_commit_is_an_error(provider: Provider) -> None:
    mock = Mock(reported_head="0" * 40)
    with pytest.raises(GitHubError, match="not the commit that was pushed"):
        await _host(provider, mock, FakeSandbox()).open_or_update(_spec(provider.repo))


async def test_a_draft_setting_is_sent_to_the_host(provider: Provider) -> None:
    mock = Mock()
    await _host(provider, mock, FakeSandbox(), draft=True).open_or_update(_spec(provider.repo))
    created = mock.bodies["create"]
    assert created["draft" if provider.name == "bitbucket" else "isDraft"] is True


async def test_an_empty_change_and_a_malformed_name_are_refused(provider: Provider) -> None:
    with pytest.raises(PublishRefused) as empty:
        await _host(provider, Mock(), FakeSandbox()).open_or_update(_spec(provider.repo, paths=()))
    assert empty.value.reason == "empty_change"
    with pytest.raises(PublishRefused) as bad:
        await _host(provider, Mock(), FakeSandbox()).open_or_update(_spec("just-a-name"))
    assert bad.value.reason == "bad_repository"
