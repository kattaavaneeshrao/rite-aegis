"""The GitLab REST v4 client, against a mocked GitLab: no network."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from aegis_sdlc.core.config import Settings
from aegis_sdlc.integrations.code_hosts import ci
from aegis_sdlc.integrations.code_hosts.github_api import GitHubError, GitHubNotFound, GitHubRateLimited
from aegis_sdlc.integrations.code_hosts.gitlab_api import (
    GitLabApi,
    GitLabError,
    GitLabNotFound,
    GitLabRateLimited,
    gitlab_configured,
    normalize_host_url,
    token_env_name,
)
from aegis_sdlc.integrations.code_hosts.port import PublishRefused

TOKEN = "glpat-SUPERSECRETTOKEN0123456789"
OWN = "glpat-OWNREPOTOKEN0123456789"
Handler = Callable[[httpx.Request], httpx.Response]
SHA = "a" * 40


def _settings(token: str | None = TOKEN) -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://u:p@localhost/db",
        redis_url="redis://localhost:6379/0",
        signing_key_file=Path("k.pem"),
        app_env="test",
        aegis_base_url="http://aegis.test",
        gitlab_token=SecretStr(token) if token else None,
        gitlab_rate_limit_max_wait_seconds=30,
        code_host_urls="https://git.example.test",
    )


def _api(
    handler: Handler,
    *,
    sleeps: list[float] | None = None,
    environ: dict[str, str] | None = None,
    host: str = "https://gitlab.com",
    settings: Settings | None = None,
) -> GitLabApi:
    async def sleep(seconds: float) -> None:
        if sleeps is not None:
            sleeps.append(seconds)

    return GitLabApi(
        settings or _settings(),
        host,
        transport=httpx.MockTransport(handler),
        sleep=sleep,
        environ=environ if environ is not None else {},
        clock=lambda: 1000.0,
    )


def _mr(**extra: object) -> dict[str, object]:
    return {
        "iid": 7,
        "web_url": "https://gitlab.com/acme/shop/-/merge_requests/7",
        "state": "opened",
        "sha": SHA,
        "source_branch": "aegis/inc-1",
        "target_branch": "main",
        "source_project_id": 5,
        "target_project_id": 5,
        "draft": False,
        **extra,
    }


# ---- merge requests ----------------------------------------------------------------------------


async def test_create_merge_request_sends_the_token_header_labels_and_removes_the_branch() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json=_mr())

    api = _api(handler)
    mr = await api.create_pull(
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
    assert request.url.raw_path == b"/api/v4/projects/acme%2Fshop/merge_requests"
    assert request.headers["PRIVATE-TOKEN"] == TOKEN
    assert "authorization" not in request.headers
    body = json.loads(request.content)
    assert body == {
        "source_branch": "aegis/inc-1",
        "target_branch": "main",
        "title": "Draft: Fix",
        "description": "body",
        "remove_source_branch": True,
        "labels": "aegis-sdlc,bug",
    }
    assert (mr.number, mr.state, mr.merged, mr.head_sha) == (7, "open", False, SHA)
    assert mr.url.endswith("/merge_requests/7")


async def test_a_nested_group_is_url_encoded_in_the_project_path() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_mr())

    await _api(handler).get_pull("group/sub", "proj", 7)
    assert seen[0].url.raw_path == b"/api/v4/projects/group%2Fsub%2Fproj/merge_requests/7"


async def test_update_merge_request_changes_title_and_description() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_mr(title="New"))

    await _api(handler).update_pull("acme", "shop", 7, title="New", body="text")
    assert seen[0].method == "PUT"
    assert seen[0].url.raw_path == b"/api/v4/projects/acme%2Fshop/merge_requests/7"
    assert json.loads(seen[0].content) == {"title": "New", "description": "text"}


async def test_state_merged_carries_the_merge_commit_and_who_merged() -> None:
    merged = _mr(state="merged", merge_commit_sha="b" * 40, merged_by={"username": "alice"})
    api = _api(lambda request: httpx.Response(200, json=merged))
    mr = await api.get_pull("acme", "shop", 7)
    assert mr.merged is True
    assert mr.state == "closed"
    assert mr.merge_commit_sha == "b" * 40
    assert mr.merged_by == "alice"


async def test_a_squash_merge_uses_the_squash_commit_and_a_fast_forward_the_head() -> None:
    squash = _mr(state="merged", squash_commit_sha="c" * 40)
    fast_forward = _mr(state="merged")
    answers = iter([squash, fast_forward])
    api = _api(lambda request: httpx.Response(200, json=next(answers)))
    assert (await api.get_pull("acme", "shop", 7)).merge_commit_sha == "c" * 40
    assert (await api.get_pull("acme", "shop", 7)).merge_commit_sha == SHA


async def test_a_closed_merge_request_is_closed_not_merged_and_has_no_merge_commit() -> None:
    api = _api(lambda request: httpx.Response(200, json=_mr(state="closed")))
    mr = await api.get_pull("acme", "shop", 7)
    assert (mr.state, mr.merged, mr.merge_commit_sha) == ("closed", False, None)


async def test_find_pull_asks_for_the_branch_and_ignores_merge_requests_from_forks() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=[_mr(iid=9, source_project_id=99), _mr(iid=8)])

    found = await _api(handler).find_pull("acme", "shop", "aegis/inc-1")
    assert found is not None and found.number == 8
    query = dict(seen[0].url.params)
    assert query["source_branch"] == "aegis/inc-1" and query["state"] == "all"
    assert await _api(lambda r: httpx.Response(200, json=[])).find_pull("acme", "shop", "aegis/x") is None


async def test_notes_and_labels() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201 if request.method == "POST" else 200, json={"id": 1})

    api = _api(handler)
    await api.comment("acme", "shop", 7, "Aegis pushed round 2")
    await api.add_labels("acme", "shop", 7, ("aegis-sdlc",))
    await api.add_labels("acme", "shop", 7, ())
    assert len(seen) == 2
    assert seen[0].method == "POST" and seen[0].url.path.endswith("/merge_requests/7/notes")
    assert json.loads(seen[0].content) == {"body": "Aegis pushed round 2"}
    assert json.loads(seen[1].content) == {"add_labels": "aegis-sdlc"}


# ---- protected branches ------------------------------------------------------------------------


async def test_a_protected_branch_is_protected_and_a_404_means_it_is_not() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.raw_path.endswith(b"/protected_branches/main"):
            return httpx.Response(200, json={"name": "main"})
        return httpx.Response(404, json={"message": "404 Not found"})

    api = _api(handler)
    assert await api.branch_is_protected("acme", "shop", "main") is True
    assert await api.branch_is_protected("acme", "shop", "dev") is False


async def test_a_branch_check_the_token_may_not_make_is_an_error_not_unprotected() -> None:
    api = _api(lambda request: httpx.Response(403, json={"message": "403 Forbidden"}))
    with pytest.raises(GitLabError) as raised:
        await api.branch_is_protected("acme", "shop", "main")
    assert raised.value.status == 403


# ---- CI ----------------------------------------------------------------------------------------


def _ci_api(pipelines: list[dict[str, object]], statuses: list[dict[str, object]]) -> GitLabApi:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/pipelines"):
            assert request.url.params["sha"] == SHA
            return httpx.Response(200, json=pipelines)
        assert path.endswith(f"/repository/commits/{SHA}/statuses")
        return httpx.Response(200, json=statuses)

    return _api(handler)


async def _verdict(pipelines: list[dict[str, object]], statuses: list[dict[str, object]]) -> ci.CiSummary:
    return ci.summarize(await _ci_api(pipelines, statuses).ci_evidence("acme", "shop", SHA))


async def test_a_successful_pipeline_is_green() -> None:
    summary = await _verdict(
        [{"id": 1, "status": "success", "source": "push"}], [{"name": "test", "status": "success"}]
    )
    assert summary.verdict == "green"


async def test_a_failed_pipeline_is_red_and_names_what_failed() -> None:
    summary = await _verdict(
        [{"id": 2, "status": "failed", "source": "push"}],
        [{"name": "unit-tests", "status": "failed"}, {"name": "lint", "status": "success"}],
    )
    assert summary.verdict == "red"
    assert "unit-tests (failure)" in summary.detail and "pipeline #2" in summary.detail


@pytest.mark.parametrize("status", ["pending", "running", "created", "manual", "waiting_for_resource"])
async def test_an_unfinished_pipeline_is_running(status: str) -> None:
    assert (await _verdict([{"id": 3, "status": status, "source": "push"}], [])).verdict == "running"


async def test_a_running_job_status_keeps_a_finished_pipeline_from_reading_green() -> None:
    summary = await _verdict(
        [{"id": 3, "status": "success", "source": "push"}], [{"name": "deploy", "status": "running"}]
    )
    assert summary.verdict == "running"


async def test_nothing_reported_is_none_and_a_canceled_pipeline_is_red() -> None:
    assert (await _verdict([], [])).verdict == "none"
    assert (await _verdict([{"id": 4, "status": "canceled", "source": "push"}], [])).verdict == "red"


async def test_only_the_newest_pipeline_of_a_source_counts() -> None:
    # newest first: a retry (id 6) passed after the first run (id 5) failed
    summary = await _verdict(
        [{"id": 6, "status": "success", "source": "push"}, {"id": 5, "status": "failed", "source": "push"}],
        [],
    )
    assert summary.verdict == "green"
    # a merge request pipeline that failed is not hidden by a passing push pipeline
    mixed = await _verdict(
        [
            {"id": 8, "status": "success", "source": "push"},
            {"id": 7, "status": "failed", "source": "merge_request_event"},
        ],
        [],
    )
    assert mixed.verdict == "red"


async def test_more_pages_than_are_read_never_read_green() -> None:
    page = [{"id": n, "status": "success", "source": f"s{n}"} for n in range(100)]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/pipelines"):
            return httpx.Response(200, json=page)
        return httpx.Response(200, json=[])

    summary = ci.summarize(await _api(handler).ci_evidence("acme", "shop", SHA))
    assert summary.verdict == "running"


# ---- errors and retries ------------------------------------------------------------------------


async def test_a_401_is_refused_as_an_invalid_token_without_the_token_in_the_message() -> None:
    api = _api(lambda request: httpx.Response(401, json={"message": f"401 Unauthorized {TOKEN}"}))
    with pytest.raises(PublishRefused) as raised:
        await api.get_pull("acme", "shop", 7)
    assert raised.value.reason == "token_invalid"
    assert TOKEN not in str(raised.value)


async def test_a_404_is_not_found_in_the_github_error_family() -> None:
    api = _api(lambda request: httpx.Response(404, json={"message": "404 Project Not Found"}))
    with pytest.raises(GitLabNotFound) as raised:
        await api.get_pull("acme", "shop", 7)
    assert isinstance(raised.value, GitHubNotFound) and isinstance(raised.value, GitHubError)
    assert str(raised.value) == "gitlab 404: 404 Project Not Found"


async def test_the_token_is_removed_from_error_text() -> None:
    api = _api(lambda request: httpx.Response(400, json={"message": f"bad value {TOKEN}"}))
    with pytest.raises(GitLabError) as raised:
        await api.get_pull("acme", "shop", 7)
    assert TOKEN not in str(raised.value) and "[redacted]" in str(raised.value)


async def test_a_short_429_is_waited_out_and_retried() -> None:
    calls: list[int] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "5"}, json={"message": "slow down"})
        return httpx.Response(200, json=_mr())

    assert (await _api(handler, sleeps=sleeps).get_pull("acme", "shop", 7)).number == 7
    assert sleeps == [5.0] and len(calls) == 2


async def test_a_long_429_raises_rate_limited_with_the_wait() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"RateLimit-Reset": "1600"}, json={"message": "limit"})

    with pytest.raises(GitLabRateLimited) as raised:
        await _api(handler).get_pull("acme", "shop", 7)
    assert isinstance(raised.value, GitHubRateLimited)
    assert raised.value.retry_after == 600.0


async def test_a_429_without_headers_asks_for_a_minute() -> None:
    with pytest.raises(GitLabRateLimited) as raised:
        await _api(lambda request: httpx.Response(429)).get_pull("acme", "shop", 7)
    assert raised.value.retry_after == 60.0


async def test_a_get_is_retried_on_a_server_error_and_a_post_is_not() -> None:
    gets: list[int] = []
    posts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        (gets if request.method == "GET" else posts).append(1)
        return httpx.Response(502)

    sleeps: list[float] = []
    api = _api(handler, sleeps=sleeps)
    with pytest.raises(GitLabError) as raised:
        await api.get_pull("acme", "shop", 7)
    assert raised.value.status == 502 and len(gets) == 3 and sleeps == [1.0, 2.0]
    with pytest.raises(GitLabError):
        await api.comment("acme", "shop", 7, "x")
    assert len(posts) == 1


async def test_an_unreachable_gitlab_is_status_zero() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    with pytest.raises(GitLabError) as raised:
        await _api(handler).comment("acme", "shop", 7, "x")
    assert raised.value.status == 0


# ---- token and clone credentials ---------------------------------------------------------------


def test_the_token_of_a_repository_wins_over_the_service_wide_one() -> None:
    env = {"SDLC_GITLAB_TOKEN_ACME_SHOP": OWN}
    api = _api(lambda r: httpx.Response(200), environ=env)
    assert api.token_for("acme", "shop") == OWN
    assert api.token_for("acme", "other") == TOKEN
    assert token_env_name("my-group/sub", "web.app") == "SDLC_GITLAB_TOKEN_MY_GROUP_SUB_WEB_APP"


def test_no_token_at_all_is_refused() -> None:
    api = _api(lambda r: httpx.Response(200), settings=_settings(None))
    with pytest.raises(PublishRefused) as raised:
        api.token_for("acme", "shop")
    assert raised.value.reason == "token_not_configured"
    assert "SDLC_GITLAB_TOKEN_ACME_SHOP" in raised.value.detail


def test_gitlab_configured_sees_both_kinds_of_token() -> None:
    bare = _settings(None)
    assert gitlab_configured(bare, {}) is False
    assert gitlab_configured(bare, {"SDLC_GITLAB_TOKEN_ACME_SHOP": "x"}) is True
    assert gitlab_configured(bare, {"SDLC_GITLAB_TOKEN_ACME_SHOP": " "}) is False
    assert gitlab_configured(_settings(), {}) is True


async def test_clone_credentials_check_the_project_and_use_the_oauth2_user() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"id": 5})

    creds = await _api(handler, host="https://git.example.test").clone_credentials("acme", "shop")
    assert (creds.url, creds.username, creds.token) == ("https://git.example.test/acme/shop", "oauth2", TOKEN)
    assert str(seen[0].url) == "https://git.example.test/api/v4/projects/acme%2Fshop"
    assert TOKEN not in repr(creds)


async def test_clone_credentials_for_an_invisible_project_are_refused() -> None:
    api = _api(lambda request: httpx.Response(404, json={"message": "404 Project Not Found"}))
    with pytest.raises(PublishRefused) as raised:
        await api.clone_credentials("acme", "shop")
    assert raised.value.reason == "project_not_accessible"


async def test_the_token_never_reaches_a_log_line(caplog: pytest.LogCaptureFixture) -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "2"})
        return httpx.Response(200, json=_mr())

    with caplog.at_level(logging.DEBUG):
        await _api(handler).get_pull("acme", "shop", 7)
    assert TOKEN not in caplog.text


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, "https://gitlab.com"),
        ("", "https://gitlab.com"),
        ("https://GitLab.Example.test/", "https://gitlab.example.test"),
    ],
)
def test_host_urls_are_normalized(value: str | None, expected: str) -> None:
    assert normalize_host_url(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "ftp://x.test",
        "http://localhost:8080",
        "https://u:p@x.test",
        "https://x.test/path",
        "https://x.test?a=1",
        "nope",
    ],
)
def test_bad_host_urls_are_refused(value: str) -> None:
    with pytest.raises(ValueError, match="host URL"):
        normalize_host_url(value)


def test_a_host_the_operator_did_not_list_gets_no_client() -> None:
    with pytest.raises(ValueError, match="not an allowed code host"):
        GitLabApi(_settings(), "https://evil.test")
