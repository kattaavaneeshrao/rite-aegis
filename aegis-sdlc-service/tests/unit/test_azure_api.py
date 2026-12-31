"""The Azure DevOps Services REST 7.1 client, against a mocked Azure DevOps: no network."""

from __future__ import annotations

import base64
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from aegis_sdlc.core.config import Settings
from aegis_sdlc.integrations.code_hosts import ci
from aegis_sdlc.integrations.code_hosts.azure_api import (
    AzureDevOpsApi,
    AzureDevOpsError,
    AzureDevOpsNotFound,
    AzureDevOpsRateLimited,
    azure_configured,
    split_azure,
    token_env_name,
)
from aegis_sdlc.integrations.code_hosts.github_api import GitHubError, GitHubNotFound, GitHubRateLimited
from aegis_sdlc.integrations.code_hosts.port import PublishRefused

PAT = "azpat-SUPERSECRETPERSONALACCESSTOKEN0123"
OWN = "azpat-OWNREPOTOKEN0123456789"
SHA = "a" * 40
REPO_ID = "11111111-2222-3333-4444-555555555555"
OWNER = "acme/web"
Handler = Callable[[httpx.Request], httpx.Response]
GIT = "/acme/web/_apis/git/repositories/shop"


def _settings(token: str | None = PAT) -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://u:p@localhost/db",
        redis_url="redis://localhost:6379/0",
        signing_key_file=Path("k.pem"),
        app_env="test",
        aegis_base_url="http://aegis.test",
        azure_devops_token=SecretStr(token) if token else None,
        azure_devops_rate_limit_max_wait_seconds=30,
        code_host_urls="https://azure.example.test",
    )


def _api(
    handler: Handler,
    *,
    sleeps: list[float] | None = None,
    environ: dict[str, str] | None = None,
    settings: Settings | None = None,
    host: str = "https://dev.azure.com",
) -> AzureDevOpsApi:
    async def sleep(seconds: float) -> None:
        if sleeps is not None:
            sleeps.append(seconds)

    return AzureDevOpsApi(
        settings or _settings(),
        host,
        transport=httpx.MockTransport(handler),
        sleep=sleep,
        environ=environ if environ is not None else {},
    )


def _pr(**extra: object) -> dict[str, object]:
    return {
        "pullRequestId": 7,
        "status": "active",
        "isDraft": False,
        "sourceRefName": "refs/heads/aegis/inc-1",
        "targetRefName": "refs/heads/main",
        "lastMergeSourceCommit": {"commitId": SHA},
        "creationDate": "2026-11-12T10:00:00Z",
        **extra,
    }


# ---- pull requests -----------------------------------------------------------------------------


async def test_create_sends_basic_auth_api_version_labels_and_draft() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json=_pr(isDraft=True))

    pr = await _api(handler).create_pull(
        OWNER,
        "shop",
        title="Fix",
        body="body",
        head="aegis/inc-1",
        base="main",
        draft=True,
        labels=("aegis-sdlc", "bug"),
    )
    request = seen[0]
    assert request.method == "POST"
    assert request.url.path == f"{GIT}/pullrequests" and request.url.params["api-version"] == "7.1"
    assert request.headers["Authorization"] == "Basic " + base64.b64encode(f":{PAT}".encode()).decode()
    assert json.loads(request.content) == {
        "sourceRefName": "refs/heads/aegis/inc-1",
        "targetRefName": "refs/heads/main",
        "title": "Fix",
        "description": "body",
        "isDraft": True,
        "completionOptions": {"deleteSourceBranch": True},
        "labels": [{"name": "aegis-sdlc"}, {"name": "bug"}],
    }
    assert (pr.number, pr.state, pr.merged, pr.head_sha, pr.draft) == (7, "open", False, SHA, True)
    assert pr.url == "https://dev.azure.com/acme/web/_git/shop/pullrequest/7"
    assert (pr.head_ref, pr.base_ref, pr.head_repo) == ("aegis/inc-1", "main", "acme/web/shop")


async def test_a_long_description_is_cut_to_what_azure_accepts() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json=_pr())

    await _api(handler).create_pull(
        OWNER, "shop", title="t", body="x" * 9000, head="h", base="main", draft=False
    )
    assert len(json.loads(seen[0].content)["description"]) == 4000


async def test_update_patches_title_and_description() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_pr())

    await _api(handler).update_pull(OWNER, "shop", 7, title="New", body="text")
    assert seen[0].method == "PATCH" and seen[0].url.path == f"{GIT}/pullrequests/7"
    assert json.loads(seen[0].content) == {"title": "New", "description": "text"}


async def test_labels_are_posted_one_by_one() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json={"name": "x"})

    api = _api(handler)
    await api.add_labels(OWNER, "shop", 7, ("aegis-sdlc", "bug"))
    await api.add_labels(OWNER, "shop", 7, ())
    assert [json.loads(r.content) for r in seen] == [{"name": "aegis-sdlc"}, {"name": "bug"}]
    assert all(r.url.path == f"{GIT}/pullrequests/7/labels" for r in seen)


async def test_completed_is_merged_with_the_merge_commit_and_who_closed_it() -> None:
    merge = "b" * 40
    data = _pr(
        status="completed",
        lastMergeCommit={"commitId": merge},
        closedBy={"displayName": "Alice A", "uniqueName": "a@x"},
    )
    pr = await _api(lambda r: httpx.Response(200, json=data)).get_pull(OWNER, "shop", 7)
    assert (pr.merged, pr.state, pr.merged_by, pr.merge_commit_sha) == (True, "closed", "Alice A", merge)


async def test_abandoned_is_closed_not_merged_and_has_no_merge_commit() -> None:
    data = _pr(status="abandoned", lastMergeCommit={"commitId": "c" * 40}, closedBy={"displayName": "Bob"})
    pr = await _api(lambda r: httpx.Response(200, json=data)).get_pull(OWNER, "shop", 7)
    assert (pr.state, pr.merged, pr.merged_by, pr.merge_commit_sha) == ("closed", False, None, None)


async def test_find_pull_searches_by_source_ref_takes_the_newest_and_ignores_forks() -> None:
    seen: list[httpx.Request] = []
    older = _pr(pullRequestId=5, creationDate="2026-11-10T10:00:00Z")
    newer = _pr(pullRequestId=8, creationDate="2026-11-12T10:00:00Z")
    fork = _pr(pullRequestId=9, creationDate="2026-11-13T10:00:00Z", forkSource={"repository": {}})

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"value": [older, fork, newer]})

    found = await _api(handler).find_pull(OWNER, "shop", "aegis/inc-1")
    assert found is not None and found.number == 8
    params = seen[0].url.params
    assert params["searchCriteria.sourceRefName"] == "refs/heads/aegis/inc-1"
    assert params["searchCriteria.status"] == "all"
    assert (
        await _api(lambda r: httpx.Response(200, json={"value": []})).find_pull(OWNER, "shop", "aegis/x")
        is None
    )


async def test_comments_are_a_thread_with_one_comment() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"id": 1})

    await _api(handler).comment(OWNER, "shop", 7, "Aegis pushed round 2")
    assert seen[0].method == "POST" and seen[0].url.path == f"{GIT}/pullrequests/7/threads"
    body = json.loads(seen[0].content)
    assert body["comments"] == [{"parentCommentId": 0, "content": "Aegis pushed round 2", "commentType": 1}]


# ---- branch policies ---------------------------------------------------------------------------


def _policies(*values: dict[str, Any]) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == GIT:
            return httpx.Response(200, json={"id": REPO_ID, "name": "shop"})
        assert request.url.path == "/acme/web/_apis/policy/configurations"
        assert request.url.params["repositoryId"] == REPO_ID
        assert request.url.params["refName"] == "refs/heads/main"
        return httpx.Response(200, json={"value": list(values)})

    return handler


def _policy(**scope: object) -> dict[str, Any]:
    return {
        "isEnabled": True,
        "isBlocking": True,
        "isDeleted": False,
        "settings": {
            "scope": [{"repositoryId": REPO_ID, "refName": "refs/heads/main", "matchKind": "Exact", **scope}]
        },
    }


async def test_an_enabled_blocking_policy_on_the_branch_protects_it() -> None:
    assert await _api(_policies(_policy())).branch_is_protected(OWNER, "shop", "main") is True


async def test_a_prefix_policy_and_a_project_wide_policy_protect_too() -> None:
    prefix = _policy(refName="refs/heads/", matchKind="Prefix")
    assert await _api(_policies(prefix)).branch_is_protected(OWNER, "shop", "main") is True
    project_wide = {"isEnabled": True, "isBlocking": True, "settings": {"scope": [{"repositoryId": None}]}}
    assert await _api(_policies(project_wide)).branch_is_protected(OWNER, "shop", "main") is True


@pytest.mark.parametrize(
    "policy",
    [
        {**_policy(), "isBlocking": False},
        {**_policy(), "isEnabled": False},
        {**_policy(), "isDeleted": True},
        _policy(refName="refs/heads/dev"),
        _policy(repositoryId="99999999-0000-0000-0000-000000000000"),
    ],
)
async def test_a_policy_that_does_not_block_or_apply_does_not_protect(policy: dict[str, Any]) -> None:
    assert await _api(_policies(policy)).branch_is_protected(OWNER, "shop", "main") is False
    assert await _api(_policies()).branch_is_protected(OWNER, "shop", "main") is False


async def test_a_forbidden_policy_check_is_an_error_not_unprotected() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == GIT:
            return httpx.Response(200, json={"id": REPO_ID})
        return httpx.Response(403, json={"message": "TF401027: you need permission"})

    with pytest.raises(AzureDevOpsError) as raised:
        await _api(handler).branch_is_protected(OWNER, "shop", "main")
    assert raised.value.status == 403


# ---- CI ----------------------------------------------------------------------------------------


def _ci_handler(
    statuses: list[dict[str, Any]], builds: list[dict[str, Any]], *, seen: list[httpx.Request] | None = None
) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        path = request.url.path
        if path == GIT:
            return httpx.Response(200, json={"id": REPO_ID})
        if path == f"{GIT}/commits/{SHA}/statuses":
            return httpx.Response(200, json={"value": statuses})
        assert path == "/acme/web/_apis/build/builds"
        assert (
            request.url.params["repositoryId"] == REPO_ID and request.url.params["repositoryType"] == "TfsGit"
        )
        return httpx.Response(200, json={"value": builds})

    return handler


def _build(number: int, status: str, result: str | None = None, **extra: Any) -> dict[str, Any]:
    return {
        "id": number,
        "buildNumber": f"2026.{number}",
        "status": status,
        **({"result": result} if result else {}),
        "definition": {"id": 4, "name": "ci"},
        "sourceVersion": SHA,
        **extra,
    }


async def _summary(statuses: list[dict[str, Any]], builds: list[dict[str, Any]]) -> ci.CiSummary:
    return ci.summarize(await _api(_ci_handler(statuses, builds)).ci_evidence(OWNER, "shop", SHA))


async def test_a_succeeded_build_and_status_are_green() -> None:
    summary = await _summary(
        [{"state": "succeeded", "context": {"genre": "continuous-integration", "name": "lint"}}],
        [_build(1, "completed", "succeeded")],
    )
    assert summary.verdict == "green"


@pytest.mark.parametrize("result", ["failed", "canceled", "partiallySucceeded"])
async def test_a_build_that_did_not_succeed_is_red_and_named(result: str) -> None:
    summary = await _summary([], [_build(2, "completed", result)])
    assert summary.verdict == "red" and "build ci 2026.2" in summary.detail


async def test_a_failed_or_errored_status_is_red() -> None:
    failed = await _summary([{"state": "failed", "context": {"genre": "sonar", "name": "gate"}}], [])
    assert failed.verdict == "red" and "sonar/gate (failure)" in failed.detail
    assert (await _summary([{"state": "error", "context": {"name": "x"}}], [])).verdict == "red"


@pytest.mark.parametrize("status", ["inProgress", "notStarted", "postponed", "cancelling"])
async def test_an_unfinished_build_is_running(status: str) -> None:
    assert (await _summary([], [_build(3, status)])).verdict == "running"


async def test_a_pending_status_is_running_and_nothing_is_none() -> None:
    assert (await _summary([{"state": "pending", "context": {"name": "x"}}], [])).verdict == "running"
    assert (await _summary([], [])).verdict == "none"


async def test_only_builds_of_this_commit_count_and_the_newest_of_a_definition_wins() -> None:
    other = _build(9, "completed", "failed", sourceVersion="f" * 40)
    pr_build = _build(8, "completed", "failed", sourceVersion="e" * 40, triggerInfo={"pr.sourceSha": SHA})
    retry = _build(7, "completed", "succeeded")
    # newest first: the retry (7) passed after the pull request validation (8) failed? no, 8 is newer and failed
    assert (await _summary([], [other, retry])).verdict == "green"
    assert (await _summary([], [pr_build, retry])).verdict == "red"
    newer_pass = _build(
        10, "completed", "succeeded", sourceVersion="e" * 40, triggerInfo={"pr.sourceSha": SHA}
    )
    assert (await _summary([], [newer_pass, pr_build])).verdict == "green"


async def test_builds_are_paged_with_the_continuation_token() -> None:
    tokens: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == GIT:
            return httpx.Response(200, json={"id": REPO_ID})
        if path.endswith("/statuses"):
            return httpx.Response(200, json={"value": []})
        token = request.url.params.get("continuationToken")
        tokens.append(token)
        if token is None:
            return httpx.Response(
                200, json={"value": [], "count": 0}, headers={"x-ms-continuationtoken": "t2"}
            )
        return httpx.Response(200, json={"value": [_build(1, "completed", "failed")]})

    summary = ci.summarize(await _api(handler).ci_evidence(OWNER, "shop", SHA))
    assert tokens == [None, "t2"] and summary.verdict == "red"


# ---- errors and retries ------------------------------------------------------------------------


@pytest.mark.parametrize("status", [401, 203])
async def test_401_and_the_203_sign_in_page_are_an_invalid_token_without_the_token_in_the_message(
    status: int,
) -> None:
    api = _api(lambda r: httpx.Response(status, text=f"<html>sign in {PAT}</html>"))
    with pytest.raises(PublishRefused) as raised:
        await api.get_pull(OWNER, "shop", 7)
    assert raised.value.reason == "token_invalid" and PAT not in str(raised.value)


async def test_a_404_is_not_found_in_the_github_error_family() -> None:
    api = _api(lambda r: httpx.Response(404, json={"message": "TF401019: repository does not exist"}))
    with pytest.raises(AzureDevOpsNotFound) as raised:
        await api.get_pull(OWNER, "shop", 7)
    assert isinstance(raised.value, GitHubNotFound) and isinstance(raised.value, GitHubError)
    assert str(raised.value) == "azure 404: TF401019: repository does not exist"


async def test_the_token_is_removed_from_error_text() -> None:
    api = _api(lambda r: httpx.Response(400, json={"message": f"bad value {PAT}"}))
    with pytest.raises(AzureDevOpsError) as raised:
        await api.get_pull(OWNER, "shop", 7)
    assert PAT not in str(raised.value) and "[redacted]" in str(raised.value)


async def test_a_short_429_is_waited_out_and_a_long_one_raises_rate_limited() -> None:
    calls: list[int] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "5"})
        return httpx.Response(200, json=_pr())

    assert (await _api(handler, sleeps=sleeps).get_pull(OWNER, "shop", 7)).number == 7
    assert sleeps == [5.0] and len(calls) == 2
    slow = _api(lambda r: httpx.Response(429, headers={"Retry-After": "600"}))
    with pytest.raises(AzureDevOpsRateLimited) as raised:
        await slow.get_pull(OWNER, "shop", 7)
    assert isinstance(raised.value, GitHubRateLimited) and raised.value.retry_after == 600.0
    with pytest.raises(AzureDevOpsRateLimited) as no_header:
        await _api(lambda r: httpx.Response(429)).get_pull(OWNER, "shop", 7)
    assert no_header.value.retry_after == 60.0


async def test_a_get_is_retried_on_a_server_error_and_a_post_is_not() -> None:
    gets: list[int] = []
    posts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        (gets if request.method == "GET" else posts).append(1)
        return httpx.Response(503)

    api = _api(handler)
    with pytest.raises(AzureDevOpsError) as raised:
        await api.get_pull(OWNER, "shop", 7)
    assert raised.value.status == 503 and len(gets) == 3
    with pytest.raises(AzureDevOpsError):
        await api.comment(OWNER, "shop", 7, "x")
    assert len(posts) == 1


async def test_an_unreachable_azure_devops_is_status_zero() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    with pytest.raises(AzureDevOpsError) as raised:
        await _api(handler).comment(OWNER, "shop", 7, "x")
    assert raised.value.status == 0


# ---- token, clone credentials, names -----------------------------------------------------------


def test_the_token_of_a_repository_wins_over_the_service_wide_one() -> None:
    api = _api(lambda r: httpx.Response(200), environ={"SDLC_AZURE_DEVOPS_TOKEN_ACME_WEB_SHOP": OWN})
    assert api.token_for(OWNER, "shop") == OWN
    assert api.token_for(OWNER, "other") == PAT
    assert token_env_name("my-org/proj.x", "web") == "SDLC_AZURE_DEVOPS_TOKEN_MY_ORG_PROJ_X_WEB"


def test_no_token_at_all_is_refused_and_configured_sees_both_kinds() -> None:
    api = _api(lambda r: httpx.Response(200), settings=_settings(None))
    with pytest.raises(PublishRefused) as raised:
        api.token_for(OWNER, "shop")
    assert raised.value.reason == "token_not_configured"
    assert "SDLC_AZURE_DEVOPS_TOKEN_ACME_WEB_SHOP" in raised.value.detail
    bare = _settings(None)
    assert azure_configured(bare, {}) is False
    assert azure_configured(bare, {"SDLC_AZURE_DEVOPS_TOKEN_ACME_WEB_SHOP": "x"}) is True
    assert azure_configured(_settings(), {}) is True


async def test_clone_credentials_check_the_repository_and_use_the_pat_user_and_git_url() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"id": REPO_ID})

    creds = await _api(handler).clone_credentials(OWNER, "shop")
    assert (creds.url, creds.username, creds.token) == (
        "https://dev.azure.com/acme/web/_git/shop",
        "pat",
        PAT,
    )
    assert seen[0].url.path == GIT and PAT not in repr(creds)


async def test_clone_credentials_of_a_repository_the_pat_cannot_see_are_refused() -> None:
    with pytest.raises(PublishRefused) as raised:
        await _api(lambda r: httpx.Response(404, json={})).clone_credentials(OWNER, "shop")
    assert raised.value.reason == "project_not_accessible"


async def test_a_host_other_than_dev_azure_com_is_used_for_the_api_and_the_clone_url() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"id": REPO_ID})

    api = _api(handler, host="https://Azure.Example.test/")
    creds = await api.clone_credentials(OWNER, "shop")
    assert creds.url == "https://azure.example.test/acme/web/_git/shop"
    assert seen[0].url.host == "azure.example.test"


def test_a_host_url_with_a_path_is_refused() -> None:
    with pytest.raises(ValueError):
        _api(lambda r: httpx.Response(200), host="https://dev.azure.com/acme")


def test_split_azure_maps_org_project_repo() -> None:
    assert split_azure("acme/web/shop") == ("acme/web", "shop")


@pytest.mark.parametrize("name", ["shop", "acme/shop", "a/b/c/d", "a//c", "a/../c", "a/b/c d", "a/b/."])
def test_split_azure_refuses_malformed_names(name: str) -> None:
    with pytest.raises(PublishRefused) as raised:
        split_azure(name)
    assert raised.value.reason == "bad_repository"


def test_a_host_the_operator_did_not_list_gets_no_client() -> None:
    with pytest.raises(ValueError, match="not an allowed code host"):
        AzureDevOpsApi(_settings(), "https://evil.test")
