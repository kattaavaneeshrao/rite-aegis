"""`revert_pull` of each code host, against mocked hosts: no network. Nothing here may merge."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import SecretStr

from aegis_sdlc.core.config import Settings
from aegis_sdlc.integrations.code_hosts.azure_api import AzureDevOpsApi
from aegis_sdlc.integrations.code_hosts.bitbucket_api import BitbucketApi
from aegis_sdlc.integrations.code_hosts.github_api import (
    TOKEN_PERMISSIONS,
    AppCredentials,
    GitHubApi,
    GitHubError,
)
from aegis_sdlc.integrations.code_hosts.gitlab_api import GitLabApi
from aegis_sdlc.integrations.code_hosts.port import PublishRefused
from aegis_sdlc.integrations.code_hosts.provider import GitHubCodeHost

Handler = Callable[[httpx.Request], httpx.Response]
NOW = 1_800_000_000.0
MERGE = "b" * 40
GIT = "/acme/web/_apis/git/repositories/shop"


def _settings(**extra: Any) -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://u:p@localhost/db",
        redis_url="redis://localhost:6379/0",
        signing_key_file=Path("k.pem"),
        app_env="test",
        aegis_base_url="http://aegis.test",
        gitlab_token=SecretStr("glpat-TOKEN0123456789"),
        azure_devops_token=SecretStr("azpat-TOKEN0123456789"),
        **extra,
    )


# ---- GitHub ------------------------------------------------------------------------------------


@pytest.fixture
def github_key(tmp_path: Path) -> Path:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path = tmp_path / "app.pem"
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    return path


def _github(key: Path, other: Handler, seen: list[httpx.Request]) -> GitHubApi:
    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/installation"):
            return httpx.Response(200, json={"id": 77})
        if request.url.path.endswith("/access_tokens"):
            return httpx.Response(
                201,
                json={
                    "token": "ghs_TOKEN0123456789",
                    "expires_at": "2027-01-15T09:00:00Z",
                    "permissions": dict(TOKEN_PERMISSIONS),
                    "repositories": [{"name": "shop"}],
                },
            )
        return other(request)

    # the credentials' clock is fixed: NOW is 2027-01-15T08:00:00Z, so the token above lives exactly one hour
    return GitHubApi(
        _settings(),
        AppCredentials(1, key, lambda: NOW),
        transport=httpx.MockTransport(handle),
    )


def _graphql_ok(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/repos/acme/shop/pulls/7":
        return httpx.Response(200, json={"number": 7, "node_id": "PR_node7", "merged": True})
    assert request.url.path == "/graphql"
    return httpx.Response(
        200,
        json={
            "data": {
                "revertPullRequest": {
                    "revertPullRequest": {
                        "number": 9,
                        "url": "https://github.com/acme/shop/pull/9",
                        "state": "OPEN",
                        "headRefName": "revert-7-fix",
                        "headRefOid": "c" * 40,
                        "baseRefName": "main",
                        "isDraft": False,
                    }
                }
            }
        },
    )


async def test_github_revert_calls_the_revert_mutation_with_the_node_id(github_key: Path) -> None:
    seen: list[httpx.Request] = []
    api = _github(github_key, _graphql_ok, seen)

    pull = await GitHubCodeHost(api).revert_pull(
        "acme", "shop", 7, title="Revert: fix", body="because", draft=False
    )

    assert (pull.number, pull.url, pull.state, pull.merged, pull.base_ref) == (
        9,
        "https://github.com/acme/shop/pull/9",
        "open",
        False,
        "main",
    )
    mutation = next(r for r in seen if r.url.path == "/graphql")
    body = json.loads(mutation.content)
    assert body["variables"] == {"id": "PR_node7", "title": "Revert: fix", "body": "because", "draft": False}
    assert "revertPullRequest" in body["query"]
    assert "merge" not in body["query"].replace("revertPullRequest", "").lower()
    assert all(r.method in ("GET", "POST") for r in seen)


async def test_github_revert_that_graphql_refuses_is_revert_not_supported(github_key: Path) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/repos/"):
            return httpx.Response(200, json={"number": 7, "node_id": "PR_node7"})
        return httpx.Response(200, json={"data": None, "errors": [{"message": "Pull request is not merged"}]})

    api = _github(github_key, refuse, [])

    with pytest.raises(PublishRefused) as excinfo:
        await api.revert_pull("acme", "shop", 7, title="t", body="b", draft=False)

    assert excinfo.value.reason == "revert_not_supported"
    assert "not merged" in excinfo.value.detail


async def test_github_enterprise_graphql_lives_beside_api_v3(github_key: Path) -> None:
    api = GitHubApi(
        _settings(github_api_url="https://ghe.example.com/api/v3"),
        AppCredentials(1, github_key, lambda: NOW),
        transport=httpx.MockTransport(lambda r: httpx.Response(500)),
    )
    assert api._graphql_url() == "https://ghe.example.com/api/graphql"
    assert (
        GitHubApi(_settings(), AppCredentials(1, github_key))._graphql_url()
        == "https://api.github.com/graphql"
    )


# ---- GitLab ------------------------------------------------------------------------------------


def _gitlab(handler: Handler) -> GitLabApi:
    async def sleep(seconds: float) -> None:
        return None

    return GitLabApi(
        _settings(),
        "https://gitlab.com",
        httpx.MockTransport(handler),
        sleep=sleep,
        environ={},
        clock=lambda: 1000.0,
    )


def _mr(**extra: object) -> dict[str, object]:
    return {
        "iid": 7,
        "web_url": "https://gitlab.com/acme/shop/-/merge_requests/7",
        "state": "merged",
        "sha": "a" * 40,
        "merge_commit_sha": MERGE,
        "source_branch": "aegis/inc-1",
        "target_branch": "main",
        "source_project_id": 5,
        "target_project_id": 5,
        "draft": False,
        **extra,
    }


async def test_gitlab_revert_branches_reverts_the_merge_commit_and_opens_a_merge_request() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path = request.url.raw_path.decode().split("?")[0]
        if request.method == "GET":
            return httpx.Response(200, json=_mr())
        if path.endswith("/repository/branches"):
            return httpx.Response(201, json={"name": request.url.params["branch"]})
        if path.endswith("/revert"):
            return httpx.Response(201, json={"id": MERGE})
        return httpx.Response(
            201,
            json=_mr(
                iid=9,
                state="opened",
                web_url="https://gitlab.com/acme/shop/-/merge_requests/9",
                merge_commit_sha=None,
                source_branch=json.loads(request.content)["source_branch"],
            ),
        )

    pull = await _gitlab(handler).revert_pull("acme", "shop", 7, title="Revert: fix", body="why", draft=False)

    assert (pull.number, pull.state, pull.merged) == (9, "open", False)
    branch = f"aegis/revert-7-{MERGE[:8]}"
    made = seen[1]
    assert (made.method, made.url.params["branch"], made.url.params["ref"]) == ("POST", branch, "main")
    revert = seen[2]
    assert revert.url.raw_path == f"/api/v4/projects/acme%2Fshop/repository/commits/{MERGE}/revert".encode()
    assert json.loads(revert.content) == {"branch": branch}
    opened = json.loads(seen[3].content)
    assert (opened["source_branch"], opened["target_branch"], opened["title"]) == (
        branch,
        "main",
        "Revert: fix",
    )
    assert not any("merge" in r.url.path.rsplit("/", 1)[-1] and r.method == "PUT" for r in seen)


async def test_gitlab_revert_conflict_drops_the_branch_and_is_not_supported() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "GET":
            return httpx.Response(200, json=_mr())
        if request.url.path.endswith("/repository/branches"):
            return httpx.Response(201, json={})
        if request.url.path.endswith("/revert"):
            return httpx.Response(400, json={"message": "Sorry, we cannot revert this commit automatically"})
        return httpx.Response(204)

    with pytest.raises(PublishRefused) as excinfo:
        await _gitlab(handler).revert_pull("acme", "shop", 7, title="t", body="b", draft=False)

    assert excinfo.value.reason == "revert_not_supported"
    assert seen[-1].method == "DELETE"
    assert (
        seen[-1]
        .url.raw_path.decode()
        .startswith("/api/v4/projects/acme%2Fshop/repository/branches/aegis%2Frevert-7")
    )


async def test_gitlab_revert_of_an_unmerged_request_is_refused_before_any_write() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_mr(state="opened", merge_commit_sha=None))

    with pytest.raises(PublishRefused) as excinfo:
        await _gitlab(handler).revert_pull("acme", "shop", 7, title="t", body="b", draft=False)

    assert excinfo.value.reason == "revert_not_supported"
    assert [r.method for r in seen] == ["GET"]


async def test_gitlab_existing_revert_branch_is_reported() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=_mr())
        return httpx.Response(400, json={"message": "Branch already exists"})

    with pytest.raises(PublishRefused) as excinfo:
        await _gitlab(handler).revert_pull("acme", "shop", 7, title="t", body="b", draft=False)

    assert excinfo.value.reason == "revert_branch_exists"


# ---- Azure DevOps ------------------------------------------------------------------------------


def _azure(handler: Handler, sleeps: list[float] | None = None) -> AzureDevOpsApi:
    async def sleep(seconds: float) -> None:
        if sleeps is not None:
            sleeps.append(seconds)

    return AzureDevOpsApi(
        _settings(), "https://dev.azure.com", transport=httpx.MockTransport(handler), sleep=sleep, environ={}
    )


def _pr(**extra: object) -> dict[str, object]:
    return {
        "pullRequestId": 7,
        "status": "completed",
        "isDraft": False,
        "sourceRefName": "refs/heads/aegis/inc-1",
        "targetRefName": "refs/heads/main",
        "lastMergeSourceCommit": {"commitId": "a" * 40},
        "lastMergeCommit": {"commitId": MERGE},
        "closedBy": {"displayName": "Alice"},
        **extra,
    }


async def test_azure_revert_waits_for_the_revert_then_opens_the_pull_request() -> None:
    seen: list[httpx.Request] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path = request.url.path
        if request.method == "GET" and path.endswith("/pullrequests/7"):
            return httpx.Response(200, json=_pr())
        if request.method == "POST" and path.endswith("/reverts"):
            return httpx.Response(202, json={"revertId": 31, "status": "queued"})
        if path.endswith("/reverts/31"):
            done = sum(1 for r in seen if r.url.path.endswith("/reverts/31")) >= 2
            return httpx.Response(200, json={"revertId": 31, "status": "completed" if done else "inProgress"})
        assert request.method == "POST" and path.endswith("/pullrequests")
        return httpx.Response(
            201,
            json=_pr(
                pullRequestId=9,
                status="active",
                sourceRefName="refs/heads/aegis/revert-7",
                lastMergeCommit=None,
            ),
        )

    pull = await _azure(handler, sleeps).revert_pull(
        "acme/web", "shop", 7, title="Revert: fix", body="why", draft=False
    )

    assert (pull.number, pull.state, pull.merged, pull.head_ref) == (9, "open", False, "aegis/revert-7")
    started = next(r for r in seen if r.method == "POST" and r.url.path == f"{GIT}/reverts")
    assert json.loads(started.content) == {
        "generatedRefName": "refs/heads/aegis/revert-7",
        "ontoRefName": "refs/heads/main",
        "source": {"pullRequestId": 7},
    }
    assert len(sleeps) == 2


async def test_azure_revert_that_conflicts_is_not_supported() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=_pr())
        return httpx.Response(200, json={"revertId": 31, "status": "conflicts"})

    with pytest.raises(PublishRefused) as excinfo:
        await _azure(handler).revert_pull("acme/web", "shop", 7, title="t", body="b", draft=False)

    assert excinfo.value.reason == "revert_not_supported"
    assert "conflicts" in excinfo.value.detail


async def test_azure_revert_of_a_pull_request_that_is_not_completed_is_refused() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        return httpx.Response(200, json=_pr(status="active", lastMergeCommit=None))

    with pytest.raises(PublishRefused) as excinfo:
        await _azure(handler).revert_pull("acme/web", "shop", 7, title="t", body="b", draft=False)

    assert excinfo.value.reason == "revert_not_supported"


async def test_azure_revert_gives_up_when_it_never_completes() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.endswith("/pullrequests/7"):
            return httpx.Response(200, json=_pr())
        return httpx.Response(200, json={"revertId": 31, "status": "inProgress"})

    with pytest.raises(PublishRefused) as excinfo:
        await _azure(handler).revert_pull("acme/web", "shop", 7, title="t", body="b", draft=False)

    assert excinfo.value.reason == "revert_not_supported"


# ---- Bitbucket ---------------------------------------------------------------------------------


async def test_bitbucket_has_no_revert_and_says_so_without_calling_the_host() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no call expected")

    api = BitbucketApi(_settings(), httpx.MockTransport(handler), environ={})

    with pytest.raises(PublishRefused) as excinfo:
        await api.revert_pull("acme", "shop", 7, title="t", body="b", draft=False)

    assert excinfo.value.reason == "revert_not_supported"


async def test_github_error_is_not_swallowed(github_key: Path) -> None:
    def broken(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"message": "boom"})

    api = _github(github_key, broken, [])

    with pytest.raises(GitHubError):
        await api.revert_pull("acme", "shop", 7, title="t", body="b", draft=False)
