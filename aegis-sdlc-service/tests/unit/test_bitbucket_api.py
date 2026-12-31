"""The Bitbucket Cloud REST 2.0 client, against a mocked Bitbucket: no network."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from aegis_sdlc.core.config import Settings
from aegis_sdlc.integrations.code_hosts import ci
from aegis_sdlc.integrations.code_hosts.bitbucket_api import (
    BitbucketApi,
    BitbucketError,
    BitbucketNotFound,
    BitbucketRateLimited,
    bitbucket_configured,
    normalize_bitbucket_host,
    split_bitbucket,
    token_env_name,
)
from aegis_sdlc.integrations.code_hosts.github_api import GitHubError, GitHubNotFound, GitHubRateLimited
from aegis_sdlc.integrations.code_hosts.port import PublishRefused

TOKEN = "bbat-SUPERSECRETBITBUCKETTOKEN0123"
OWN = "bbat-OWNREPOTOKEN0123456789"
SHA = "a" * 40
SHORT = SHA[:12]
Handler = Callable[[httpx.Request], httpx.Response]


def _settings(token: str | None = TOKEN) -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://u:p@localhost/db",
        redis_url="redis://localhost:6379/0",
        signing_key_file=Path("k.pem"),
        app_env="test",
        aegis_base_url="http://aegis.test",
        bitbucket_token=SecretStr(token) if token else None,
        bitbucket_rate_limit_max_wait_seconds=30,
    )


def _api(
    handler: Handler,
    *,
    sleeps: list[float] | None = None,
    environ: dict[str, str] | None = None,
    settings: Settings | None = None,
) -> BitbucketApi:
    async def sleep(seconds: float) -> None:
        if sleeps is not None:
            sleeps.append(seconds)

    return BitbucketApi(
        settings or _settings(),
        transport=httpx.MockTransport(handler),
        sleep=sleep,
        environ=environ if environ is not None else {},
    )


def _pr(**extra: object) -> dict[str, object]:
    return {
        "id": 7,
        "state": "OPEN",
        "draft": False,
        "links": {"html": {"href": "https://bitbucket.org/acme/shop/pull-requests/7"}},
        "source": {
            "branch": {"name": "aegis/inc-1"},
            "commit": {"hash": SHA},
            "repository": {"full_name": "acme/shop"},
        },
        "destination": {"branch": {"name": "main"}, "repository": {"full_name": "acme/shop"}},
        **extra,
    }


# ---- pull requests -----------------------------------------------------------------------------


async def test_create_sends_bearer_token_close_source_branch_and_the_labels_in_the_description() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json=_pr())

    pr = await _api(handler).create_pull(
        "acme",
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
    assert request.url.raw_path == b"/2.0/repositories/acme/shop/pullrequests"
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert json.loads(request.content) == {
        "title": "Fix",
        "description": "body\n\nlabels: aegis-sdlc, bug",
        "source": {"branch": {"name": "aegis/inc-1"}},
        "destination": {"branch": {"name": "main"}},
        "close_source_branch": True,
        "draft": True,
    }
    assert (pr.number, pr.state, pr.merged, pr.head_sha, pr.head_repo) == (7, "open", False, SHA, "acme/shop")
    assert pr.url.endswith("/pull-requests/7")


async def test_update_changes_title_and_description() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_pr())

    await _api(handler).update_pull("acme", "shop", 7, title="New", body="text")
    assert seen[0].method == "PUT" and seen[0].url.raw_path == b"/2.0/repositories/acme/shop/pullrequests/7"
    assert json.loads(seen[0].content) == {"title": "New", "description": "text"}


async def test_labels_are_not_a_call() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request expected")

    await _api(handler).add_labels("acme", "shop", 7, ("aegis-sdlc",))


async def test_merged_carries_the_full_merge_commit_who_closed_it_and_resolves_short_hashes() -> None:
    merge = "b" * 40
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if "/commit/" in path:
            short = path.rsplit("/", 1)[1]
            asked.append(short)
            return httpx.Response(200, json={"hash": SHA if short == SHORT else merge})
        data = _pr(state="MERGED", merge_commit={"hash": merge[:12]}, closed_by={"nickname": "alice"})
        data["source"] = {
            "branch": {"name": "aegis/inc-1"},
            "commit": {"hash": SHORT},
            "repository": {"full_name": "acme/shop"},
        }
        return httpx.Response(200, json=data)

    pr = await _api(handler).get_pull("acme", "shop", 7)
    assert (pr.merged, pr.state, pr.merged_by) == (True, "closed", "alice")
    assert pr.head_sha == SHA and pr.merge_commit_sha == merge
    assert asked == [SHORT, merge[:12]]


@pytest.mark.parametrize("state", ["DECLINED", "SUPERSEDED"])
async def test_declined_is_closed_not_merged_and_has_no_merge_commit(state: str) -> None:
    api = _api(lambda r: httpx.Response(200, json=_pr(state=state, closed_by={"nickname": "bob"})))
    pr = await api.get_pull("acme", "shop", 7)
    assert (pr.state, pr.merged, pr.merged_by, pr.merge_commit_sha) == ("closed", False, None, None)


async def test_find_pull_asks_for_the_branch_in_every_state_and_ignores_forks() -> None:
    seen: list[httpx.Request] = []
    fork = _pr(id=9)
    fork["source"] = {
        "branch": {"name": "aegis/inc-1"},
        "commit": {"hash": SHA},
        "repository": {"full_name": "someone/shop"},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"values": [fork, _pr(id=8)]})

    found = await _api(handler).find_pull("acme", "shop", 'aegis/in"c-1')
    assert found is not None and found.number == 8
    params = seen[0].url.params
    assert params["q"] == 'source.branch.name="aegis/in\\"c-1"'
    assert params.get_list("state") == ["OPEN", "MERGED", "DECLINED", "SUPERSEDED"]
    none = _api(lambda r: httpx.Response(200, json={"values": []}))
    assert await none.find_pull("acme", "shop", "aegis/x") is None


async def test_comments() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json={"id": 1})

    await _api(handler).comment("acme", "shop", 7, "Aegis pushed round 2")
    assert seen[0].method == "POST" and seen[0].url.path.endswith("/pullrequests/7/comments")
    assert json.loads(seen[0].content) == {"content": {"raw": "Aegis pushed round 2"}}


# ---- branch restrictions -----------------------------------------------------------------------


def _restrictions(*values: Mapping[str, object], model: Mapping[str, object] | None = None) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/branch-restrictions"):
            return httpx.Response(200, json={"values": list(values)})
        assert request.url.path.endswith("/effective-branching-model")
        return httpx.Response(200, json=model or {})

    return handler


async def test_a_push_restriction_on_the_branch_protects_it() -> None:
    glob = {"kind": "push", "branch_match_kind": "glob", "pattern": "main"}
    api = _api(_restrictions(glob))
    assert await api.branch_is_protected("acme", "shop", "main") is True
    assert await api.branch_is_protected("acme", "shop", "dev") is False


async def test_a_glob_pattern_and_the_kind_are_read() -> None:
    api = _api(
        _restrictions(
            {"kind": "delete", "branch_match_kind": "glob", "pattern": "main"},
            {"kind": "restrict_merges", "branch_match_kind": "glob", "pattern": "release/*"},
        )
    )
    assert await api.branch_is_protected("acme", "shop", "release/1.0") is True
    assert await api.branch_is_protected("acme", "shop", "main") is False


async def test_a_branching_model_restriction_resolves_the_production_branch() -> None:
    restriction = {"kind": "push", "branch_match_kind": "branching_model", "branch_type": "production"}
    model = {"production": {"branch": {"name": "main"}}, "development": {"branch": {"name": "dev"}}}
    api = _api(_restrictions(restriction, model=model))
    assert await api.branch_is_protected("acme", "shop", "main") is True
    assert await api.branch_is_protected("acme", "shop", "dev") is False


async def test_no_restrictions_means_unprotected_and_a_forbidden_check_is_an_error() -> None:
    assert await _api(_restrictions()).branch_is_protected("acme", "shop", "main") is False
    api = _api(lambda r: httpx.Response(403, json={"error": {"message": "no admin"}}))
    with pytest.raises(BitbucketError) as raised:
        await api.branch_is_protected("acme", "shop", "main")
    assert raised.value.status == 403 and "no admin" in str(raised.value)


async def test_restrictions_are_followed_across_pages_on_this_api_only() -> None:
    pages: list[str] = []
    next_page = "https://api.bitbucket.org/2.0/repositories/acme/shop/branch-restrictions?page=2"

    def handler(request: httpx.Request) -> httpx.Response:
        pages.append(str(request.url))
        if len(pages) == 1:
            return httpx.Response(200, json={"values": [], "next": next_page})
        rule = {"kind": "push", "branch_match_kind": "glob", "pattern": "main"}
        return httpx.Response(200, json={"values": [rule]})

    assert await _api(handler).branch_is_protected("acme", "shop", "main") is True
    assert len(pages) == 2 and "page=2" in pages[1]

    seen: list[httpx.Request] = []

    def evil(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"values": [], "next": "https://evil.test/steal"})

    assert await _api(evil).branch_is_protected("acme", "shop", "main") is False
    assert len(seen) == 1


# ---- CI ----------------------------------------------------------------------------------------


def _statuses(statuses: list[dict[str, object]]) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/2.0/repositories/acme/shop/commit/{SHA}/statuses"
        return httpx.Response(200, json={"values": statuses})

    return handler


async def _summary(statuses: list[dict[str, object]]) -> ci.CiSummary:
    return ci.summarize(await _api(_statuses(statuses)).ci_evidence("acme", "shop", SHA))


async def test_successful_builds_are_green() -> None:
    summary = await _summary([{"key": "pipe", "name": "Pipeline", "state": "SUCCESSFUL"}])
    assert summary.verdict == "green"


async def test_a_failed_or_stopped_build_is_red_and_named() -> None:
    summary = await _summary(
        [
            {"key": "unit", "name": "unit-tests", "state": "FAILED"},
            {"key": "lint", "name": "lint", "state": "SUCCESSFUL"},
            {"key": "e2e", "name": "e2e", "state": "STOPPED"},
        ]
    )
    assert summary.verdict == "red"
    assert "unit-tests (failure)" in summary.detail and "e2e (error)" in summary.detail


async def test_an_in_progress_build_is_running_and_nothing_is_none() -> None:
    assert (await _summary([{"key": "p", "name": "p", "state": "INPROGRESS"}])).verdict == "running"
    assert (await _summary([])).verdict == "none"


async def test_the_newest_status_of_a_key_counts() -> None:
    summary = await _summary(
        [
            {"key": "p", "name": "p", "state": "FAILED", "updated_on": "2026-11-12T10:00:00Z"},
            {"key": "p", "name": "p", "state": "SUCCESSFUL", "updated_on": "2026-11-12T11:00:00Z"},
        ]
    )
    assert summary.verdict == "green"


async def test_more_pages_than_are_read_never_read_green() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "values": [{"key": "p", "name": "p", "state": "SUCCESSFUL"}],
                "next": "https://api.bitbucket.org/2.0/more",
            },
        )

    summary = ci.summarize(await _api(handler).ci_evidence("acme", "shop", SHA))
    assert summary.verdict == "running"


# ---- errors and retries ------------------------------------------------------------------------


async def test_a_401_is_refused_as_an_invalid_token_without_the_token_in_the_message() -> None:
    api = _api(lambda r: httpx.Response(401, json={"error": {"message": f"bad {TOKEN}"}}))
    with pytest.raises(PublishRefused) as raised:
        await api.get_pull("acme", "shop", 7)
    assert raised.value.reason == "token_invalid" and TOKEN not in str(raised.value)


async def test_a_404_is_not_found_in_the_github_error_family() -> None:
    api = _api(lambda r: httpx.Response(404, json={"error": {"message": "No such pull request"}}))
    with pytest.raises(BitbucketNotFound) as raised:
        await api.get_pull("acme", "shop", 7)
    assert isinstance(raised.value, GitHubNotFound) and isinstance(raised.value, GitHubError)
    assert str(raised.value) == "bitbucket 404: No such pull request"


async def test_the_token_is_removed_from_error_text() -> None:
    api = _api(lambda r: httpx.Response(400, json={"error": {"message": f"bad value {TOKEN}"}}))
    with pytest.raises(BitbucketError) as raised:
        await api.get_pull("acme", "shop", 7)
    assert TOKEN not in str(raised.value) and "[redacted]" in str(raised.value)


async def test_a_short_429_is_waited_out_and_a_long_one_raises_rate_limited() -> None:
    calls: list[int] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "5"})
        return httpx.Response(200, json=_pr())

    assert (await _api(handler, sleeps=sleeps).get_pull("acme", "shop", 7)).number == 7
    assert sleeps == [5.0] and len(calls) == 2
    slow = _api(lambda r: httpx.Response(429, headers={"Retry-After": "600"}))
    with pytest.raises(BitbucketRateLimited) as raised:
        await slow.get_pull("acme", "shop", 7)
    assert isinstance(raised.value, GitHubRateLimited) and raised.value.retry_after == 600.0
    with pytest.raises(BitbucketRateLimited) as no_header:
        await _api(lambda r: httpx.Response(429)).get_pull("acme", "shop", 7)
    assert no_header.value.retry_after == 60.0


async def test_a_get_is_retried_on_a_server_error_and_a_post_is_not() -> None:
    gets: list[int] = []
    posts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        (gets if request.method == "GET" else posts).append(1)
        return httpx.Response(502)

    api = _api(handler)
    with pytest.raises(BitbucketError) as raised:
        await api.get_pull("acme", "shop", 7)
    assert raised.value.status == 502 and len(gets) == 3
    with pytest.raises(BitbucketError):
        await api.comment("acme", "shop", 7, "x")
    assert len(posts) == 1


async def test_an_unreachable_bitbucket_is_status_zero() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    with pytest.raises(BitbucketError) as raised:
        await _api(handler).comment("acme", "shop", 7, "x")
    assert raised.value.status == 0


# ---- token, clone credentials, names -----------------------------------------------------------


def test_the_token_of_a_repository_wins_over_the_service_wide_one() -> None:
    api = _api(lambda r: httpx.Response(200), environ={"SDLC_BITBUCKET_TOKEN_ACME_SHOP": OWN})
    assert api.token_for("acme", "shop") == OWN
    assert api.token_for("acme", "other") == TOKEN
    assert token_env_name("my-ws", "web.app") == "SDLC_BITBUCKET_TOKEN_MY_WS_WEB_APP"


def test_no_token_at_all_is_refused_and_configured_sees_both_kinds() -> None:
    api = _api(lambda r: httpx.Response(200), settings=_settings(None))
    with pytest.raises(PublishRefused) as raised:
        api.token_for("acme", "shop")
    assert raised.value.reason == "token_not_configured"
    assert "SDLC_BITBUCKET_TOKEN_ACME_SHOP" in raised.value.detail
    bare = _settings(None)
    assert bitbucket_configured(bare, {}) is False
    assert bitbucket_configured(bare, {"SDLC_BITBUCKET_TOKEN_ACME_SHOP": "x"}) is True
    assert bitbucket_configured(_settings(), {}) is True


async def test_clone_credentials_check_the_repository_and_use_the_x_token_auth_user() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"slug": "shop"})

    creds = await _api(handler).clone_credentials("acme", "shop")
    assert (creds.url, creds.username, creds.token) == (
        "https://bitbucket.org/acme/shop",
        "x-token-auth",
        TOKEN,
    )
    assert seen[0].url.path == "/2.0/repositories/acme/shop"
    assert TOKEN not in repr(creds)


async def test_clone_credentials_of_a_repository_the_token_cannot_see_are_refused() -> None:
    with pytest.raises(PublishRefused) as raised:
        await _api(lambda r: httpx.Response(404, json={})).clone_credentials("acme", "shop")
    assert raised.value.reason == "project_not_accessible"


@pytest.mark.parametrize("name", ["acme/shop", "my-ws/web.app"])
def test_split_bitbucket(name: str) -> None:
    assert split_bitbucket(name) == tuple(name.split("/"))


@pytest.mark.parametrize("name", ["shop", "a/b/c", "/shop", "a/..", "a/b c", "a/"])
def test_split_bitbucket_refuses_malformed_names(name: str) -> None:
    with pytest.raises(PublishRefused) as raised:
        split_bitbucket(name)
    assert raised.value.reason == "bad_repository"


def test_the_only_bitbucket_host_is_bitbucket_org() -> None:
    assert normalize_bitbucket_host(None) == "https://bitbucket.org"
    assert normalize_bitbucket_host("https://Bitbucket.org/") == "https://bitbucket.org"
    with pytest.raises(ValueError):
        normalize_bitbucket_host("https://bitbucket.example.test")
