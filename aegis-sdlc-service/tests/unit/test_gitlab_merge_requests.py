"""The GitLab publish flow (`GitLabMergeRequests`): protection, push, open or update, refusals. No network, no sandbox."""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import async_sessionmaker

from aegis_sdlc.core.config import Settings
from aegis_sdlc.integrations.code_hosts.github_api import GitHubError
from aegis_sdlc.integrations.code_hosts.gitlab import GitLabMergeRequests, split_project
from aegis_sdlc.integrations.code_hosts.gitlab_api import GitLabApi
from aegis_sdlc.integrations.code_hosts.port import MergeRequestSpec, PublishRefused
from aegis_sdlc.repositories import workspaces as workspaces_repo
from aegis_sdlc.sandbox.client import SandboxError
from aegis_sdlc.sandbox.models import PushRequest, PushResult

TOKEN = "glpat-PUBLISHSECRETTOKEN0123456789"
HEAD = "d" * 40
BASE = "e" * 40
ITEM = uuid.uuid4()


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


def _mr(**extra: object) -> dict[str, object]:
    return {
        "iid": 3,
        "web_url": "https://gitlab.com/acme/shop/-/merge_requests/3",
        "state": "opened",
        "sha": HEAD,
        "source_branch": "aegis/inc-1",
        "target_branch": "main",
        "source_project_id": 5,
        "target_project_id": 5,
        **extra,
    }


def _raw(request: httpx.Request) -> str:
    """The path as sent (the project path stays `acme%2Fshop`)."""
    return request.url.raw_path.decode().split("?")[0]


class Gitlab:
    """A tiny GitLab: protected branches and at most one existing merge request."""

    def __init__(self, *, protected: bool = True, existing: dict[str, object] | None = None) -> None:
        self.protected = protected
        self.existing = existing
        self.calls: list[tuple[str, str]] = []
        self.bodies: dict[str, object] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = _raw(request)
        self.calls.append((request.method, path))
        if request.method == "GET" and path.endswith("/protected_branches/main"):
            return httpx.Response(200 if self.protected else 404, json={"message": "404 Not found"})
        if request.method == "GET" and path.endswith("/projects/acme%2Fshop"):
            return httpx.Response(200, json={"id": 5})
        if request.method == "GET" and path.endswith("/merge_requests"):
            return httpx.Response(200, json=[self.existing] if self.existing else [])
        if request.method == "GET" and "/merge_requests/" in path:
            return httpx.Response(200, json=_mr())
        if request.method == "POST" and path.endswith("/merge_requests"):
            self.bodies["create"] = json.loads(request.content)
            return httpx.Response(201, json=_mr())
        if request.method == "PUT":
            self.bodies["update"] = json.loads(request.content)
            return httpx.Response(200, json=_mr())
        if request.method == "POST" and path.endswith("/notes"):
            self.bodies["note"] = json.loads(request.content)
            return httpx.Response(201, json={"id": 1})
        return httpx.Response(500)


def _settings(token: str | None = TOKEN, **extra: object) -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://u:p@localhost/db",
        redis_url="redis://localhost:6379/0",
        signing_key_file=Path("k.pem"),
        app_env="test",
        aegis_base_url="http://aegis.test",
        gitlab_token=SecretStr(token) if token else None,
        **extra,  # type: ignore[arg-type]
    )


def _spec(**extra: object) -> MergeRequestSpec:
    fields: dict[str, object] = {
        "work_item_id": str(ITEM),
        "repo_full_name": "acme/shop",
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
    monkeypatch.setenv("SDLC_SANDBOX_GIT_HOSTS", "gitlab.com")

    async def get(session: object, work_item_id: uuid.UUID) -> _Row:
        return _Row()

    monkeypatch.setattr(workspaces_repo, "get", get)


def _host(
    gitlab: Callable[[httpx.Request], httpx.Response],
    sandbox: FakeSandbox,
    cfg: Settings | None = None,
) -> GitLabMergeRequests:
    settings = cfg or _settings()
    api = GitLabApi(settings, "https://gitlab.com", transport=httpx.MockTransport(gitlab), environ={})
    return GitLabMergeRequests(settings, api, sandbox, async_sessionmaker())  # type: ignore[arg-type]


async def test_a_first_publish_pushes_with_the_gitlab_url_and_opens_a_labelled_request() -> None:
    gitlab, sandbox = Gitlab(), FakeSandbox()
    ref = await _host(gitlab, sandbox).open_or_update(_spec(labels=("aegis-sdlc",)))
    assert (ref.branch, ref.number, ref.head_sha) == ("aegis/inc-1", 3, HEAD)
    assert ref.url.endswith("/merge_requests/3")
    push = sandbox.pushes[0]
    assert push.url == "https://gitlab.com/acme/shop" and push.token == TOKEN
    assert (push.base_commit, push.expected_remote_head, push.paths) == (BASE, None, ["a.py"])
    created = gitlab.bodies["create"]
    assert isinstance(created, dict)
    assert created["labels"] == "aegis-sdlc" and created["remove_source_branch"] is True
    assert str(created["description"]).startswith("Details") and "INC-1" in str(created["description"])
    assert gitlab.calls[0] == ("GET", "/api/v4/projects/acme%2Fshop/protected_branches/main")


async def test_a_later_round_updates_the_open_request_and_leaves_a_note() -> None:
    gitlab, sandbox = Gitlab(existing=_mr()), FakeSandbox()
    ref = await _host(gitlab, sandbox).open_or_update(_spec(round=2, previous_head_sha="f" * 40))
    assert ref.number == 3
    assert sandbox.pushes[0].expected_remote_head == "f" * 40
    assert "create" not in gitlab.bodies and "update" in gitlab.bodies
    note = gitlab.bodies["note"]
    assert isinstance(note, dict) and "round 2" in str(note["body"]) and HEAD[:12] in str(note["body"])


async def test_an_unchanged_round_leaves_no_note() -> None:
    gitlab, sandbox = Gitlab(existing=_mr()), FakeSandbox(changed=False)
    await _host(gitlab, sandbox).open_or_update(_spec(round=2))
    assert "note" not in gitlab.bodies


async def test_an_unprotected_target_branch_is_refused_before_anything_is_pushed() -> None:
    gitlab, sandbox = Gitlab(protected=False), FakeSandbox()
    with pytest.raises(PublishRefused) as raised:
        await _host(gitlab, sandbox).open_or_update(_spec())
    assert raised.value.reason == "base_not_protected" and sandbox.pushes == []


async def test_protection_can_be_switched_off() -> None:
    gitlab, sandbox = Gitlab(protected=False), FakeSandbox()
    host = _host(gitlab, sandbox, _settings(gitlab_require_protected_base=False))
    await host.open_or_update(_spec())
    assert len(sandbox.pushes) == 1


async def test_a_closed_merge_request_is_refused() -> None:
    gitlab, sandbox = Gitlab(existing=_mr(state="closed")), FakeSandbox()
    with pytest.raises(PublishRefused) as raised:
        await _host(gitlab, sandbox).open_or_update(_spec())
    assert raised.value.reason == "pull_request_closed"


async def test_a_branch_the_service_must_not_push_to_is_refused() -> None:
    with pytest.raises(PublishRefused) as raised:
        await _host(Gitlab(), FakeSandbox()).open_or_update(_spec(branch_name="main"))
    assert raised.value.reason == "branch_not_allowed"


async def test_a_sandbox_branch_moved_error_is_a_refusal_and_others_propagate() -> None:
    moved = FakeSandbox(error=SandboxError("branch_moved", "the remote moved", 409))
    with pytest.raises(PublishRefused) as raised:
        await _host(Gitlab(), moved).open_or_update(_spec())
    assert raised.value.reason == "branch_moved"
    down = FakeSandbox(error=SandboxError("push_failed", "no", 502))
    with pytest.raises(SandboxError):
        await _host(Gitlab(), down).open_or_update(_spec())


async def test_a_missing_token_is_refused_without_calling_gitlab() -> None:
    gitlab = Gitlab()
    with pytest.raises(PublishRefused) as raised:
        await _host(gitlab, FakeSandbox(), _settings(None)).open_or_update(_spec())
    assert raised.value.reason == "token_not_configured" and gitlab.calls == []


async def test_a_head_that_is_not_the_pushed_commit_is_an_error() -> None:
    def gitlab(request: httpx.Request) -> httpx.Response:
        path = _raw(request)
        if path.endswith("/protected_branches/main"):
            return httpx.Response(200, json={})
        if path.endswith("/projects/acme%2Fshop"):
            return httpx.Response(200, json={"id": 5})
        if request.method == "GET" and path.endswith("/merge_requests"):
            return httpx.Response(200, json=[])
        return httpx.Response(201 if request.method == "POST" else 200, json=_mr(sha="0" * 40))

    with pytest.raises(GitHubError, match="not the commit that was pushed"):
        await _host(gitlab, FakeSandbox()).open_or_update(_spec())


async def test_a_draft_setting_prefixes_the_title() -> None:
    gitlab = Gitlab()
    await _host(gitlab, FakeSandbox(), _settings(gitlab_draft_mr=True)).open_or_update(_spec())
    created = gitlab.bodies["create"]
    assert isinstance(created, dict) and created["title"] == "Draft: Fix the thing"


@pytest.mark.parametrize(("name", "expected"), [("acme/shop", ("acme", "shop")), ("a/b/c", ("a/b", "c"))])
def test_split_project(name: str, expected: tuple[str, str]) -> None:
    assert split_project(name) == expected


@pytest.mark.parametrize("name", ["shop", "/shop", "a/../c", "a//c", "a/b c", "a/."])
def test_split_project_refuses_malformed_names(name: str) -> None:
    with pytest.raises(PublishRefused) as raised:
        split_project(name)
    assert raised.value.reason == "bad_repository"
