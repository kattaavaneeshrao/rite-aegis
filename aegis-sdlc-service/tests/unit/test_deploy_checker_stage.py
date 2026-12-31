"""The deployment checker: CI on the merge commit and the app showing it, with fakes (no network, no database)."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self

import httpx

from aegis_sdlc.agents.deploy_check.stage import DeployCheckerStage
from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import Stage
from aegis_sdlc.integrations.code_hosts.github_api import CheckRun, CiEvidence, PullInfo
from aegis_sdlc.models.tables import Repository, WorkItem
from aegis_sdlc.pipeline.base import PreviousOutcome, StageContext, WorkItemSnapshot
from aegis_sdlc.pipeline.outcomes import Deployed, Failed, NotDeployed, NotYet, StageOutcome

SHA = "0123456789abcdef0123456789abcdef01234567"
NOW = datetime(2026, 11, 11, 12, 0, tzinfo=UTC)
APP = "https://app.example.test"


class _Session:
    def __init__(self, repository: object | None, repository_id: uuid.UUID | None) -> None:
        self._repository = repository
        self._repository_id = repository_id

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def get(self, model: type, key: object) -> Any:
        if model is WorkItem:
            return SimpleNamespace(repository_id=self._repository_id, environment=None)
        assert model is Repository
        return self._repository


def _factory(
    *, app_url: str | None = APP, version_url: str | None = None, repository_id: uuid.UUID | None = None
) -> Any:
    repository = SimpleNamespace(
        app_url=app_url,
        app_version_url=version_url,
        app_write_allowed=False,
        app_auth_env=None,
        provider="github",
        host_url=None,
    )
    rid = repository_id or uuid.uuid4()
    return lambda: _Session(repository, rid)


class _Github:
    def __init__(self, runs: tuple[CheckRun, ...], *, merged: bool = True, sha: str | None = SHA) -> None:
        self._runs = runs
        self._pull = PullInfo(
            number=7,
            url="u",
            state="closed",
            merged=merged,
            merged_by="alice",
            head_sha="h",
            head_ref="b",
            head_repo=None,
            base_ref="main",
            draft=False,
            merge_commit_sha=sha,
        )
        self.asked: list[str] = []

    async def get_pull(self, owner: str, repo: str, number: int) -> PullInfo:
        return self._pull

    async def ci_evidence(self, owner: str, repo: str, sha: str) -> CiEvidence:
        self.asked.append(sha)
        return CiEvidence(check_runs=self._runs)


GREEN = (CheckRun("build", "completed", "success"), CheckRun("lint", "completed", "skipped"))
RUNNING = (CheckRun("build", "in_progress", None),)
RED = (CheckRun("build", "completed", "failure"),)


def _http(
    status: int = 200, body: str = "", seen: list[str] | None = None
) -> Callable[[], httpx.AsyncClient]:
    def handle(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request.url.path)
        return httpx.Response(status, content=body.encode())

    return lambda: httpx.AsyncClient(transport=httpx.MockTransport(handle))


def _stage(
    github: _Github,
    factory: Any,
    http: Callable[[], httpx.AsyncClient],
    *,
    now: datetime = NOW,
    timeout: int = 3600,
) -> DeployCheckerStage:
    settings = Settings(
        database_url="postgresql+asyncpg://u:p@db/aegis_sdlc",
        redis_url="redis://redis:6379/0",
        signing_key_file=Path("k.pem"),
        deploy_timeout_seconds=timeout,
    )
    return DeployCheckerStage(github, factory, settings, http, lambda: now)


def _ctx(*previous: StageOutcome, pr_number: int | None = 7) -> StageContext:
    item = WorkItemSnapshot(
        id=uuid.uuid4(),
        client_id="aegis",
        incident_id="INC-1",
        diagnosis_id="D-1",
        plan_id="PLAN-1",
        repo_full_name="acme/shop",
        base_branch="main",
        acceptance_check="check",
        reproducible=None,
        branch_name=None,
        pr_number=pr_number,
        pr_url=None,
    )
    return StageContext(
        stage=Stage.DEPLOY_CHECKER,
        stage_run_id=uuid.uuid4(),
        attempt=1,
        round=1,
        work_item=item,
        previous_outcomes=tuple(PreviousOutcome(Stage.DEPLOY_CHECKER, 1, o) for o in previous),
    )


async def test_green_ci_and_a_version_body_with_the_sha_is_deployed() -> None:
    seen: list[str] = []
    stage = _stage(
        _Github(GREEN), _factory(version_url=f"{APP}/version"), _http(body=f"build {SHA[:12]}", seen=seen)
    )

    outcome = await stage.run(_ctx())

    assert isinstance(outcome, Deployed)
    assert outcome.head_sha == SHA
    assert "CI green" in outcome.evidence and SHA[:7] in outcome.evidence
    assert seen == ["/version"]


async def test_a_seven_character_sha_in_any_case_matches() -> None:
    stage = _stage(
        _Github(GREEN), _factory(version_url="/version"), _http(body=f"version: {SHA[:7].upper()}")
    )

    assert isinstance(await stage.run(_ctx()), Deployed)


async def test_a_version_body_with_another_commit_waits_then_fails_at_the_deadline() -> None:
    github, factory, http = _Github(GREEN), _factory(version_url="/version"), _http(body="build abcdef0")

    waiting = await _stage(github, factory, http).run(_ctx())
    assert isinstance(waiting, NotYet)
    assert "does not show" in waiting.waiting_for
    assert waiting.since == NOW.isoformat()

    later = NOW + timedelta(seconds=3601)
    failed = await _stage(github, factory, http, now=later).run(_ctx(waiting))
    assert isinstance(failed, NotDeployed)
    assert failed.reason.startswith("deploy_not_confirmed: ")


async def test_pending_ci_waits_instead_of_failing_before_the_deadline() -> None:
    stage = _stage(_Github(RUNNING), _factory(version_url="/version"), _http(body=SHA))

    outcome = await stage.run(_ctx())

    assert isinstance(outcome, NotYet)
    assert outcome.waiting_for == "CI is still running"


async def test_the_deadline_counts_from_the_first_check() -> None:
    first = NotYet(waiting_for="CI is still running", since=NOW.isoformat())
    github, factory, http = _Github(RUNNING), _factory(), _http()

    inside = await _stage(github, factory, http, now=NOW + timedelta(seconds=3599)).run(_ctx(first))
    outside = await _stage(github, factory, http, now=NOW + timedelta(seconds=3600)).run(_ctx(first))

    assert isinstance(inside, NotYet) and inside.since == NOW.isoformat()
    assert outside == NotDeployed(reason="deploy_not_confirmed: CI is still running")


async def test_failed_ci_is_not_deployed_at_once_with_the_check_names() -> None:
    stage = _stage(_Github(RED), _factory(), _http())

    outcome = await stage.run(_ctx())

    assert isinstance(outcome, NotDeployed)
    assert outcome.reason.startswith("ci_failed: ") and "build" in outcome.reason


async def test_without_a_version_url_a_2xx_from_the_root_after_green_ci_is_deployed() -> None:
    seen: list[str] = []
    github = _Github(GREEN)
    stage = _stage(github, _factory(), _http(204, seen=seen))

    outcome = await stage.run(_ctx())

    assert isinstance(outcome, Deployed)
    assert "204" in outcome.evidence
    assert seen == ["/"]
    assert github.asked == [SHA]


async def test_the_root_is_not_asked_while_ci_is_not_green() -> None:
    seen: list[str] = []
    outcome = await _stage(_Github(RUNNING), _factory(), _http(seen=seen)).run(_ctx())

    assert isinstance(outcome, NotYet)
    assert seen == []


async def test_a_server_error_from_the_root_waits() -> None:
    outcome = await _stage(_Github(GREEN), _factory(), _http(503)).run(_ctx())

    assert isinstance(outcome, NotYet)
    assert "503" in outcome.waiting_for


async def test_no_app_profile_is_not_deployed() -> None:
    outcome = await _stage(_Github(GREEN), _factory(app_url=None), _http()).run(_ctx())

    assert outcome == NotDeployed(reason="no_app_profile")


async def test_a_version_url_on_another_host_is_refused_at_once() -> None:
    stage = _stage(_Github(GREEN), _factory(version_url="https://evil.test/v"), _http(body=SHA))

    outcome = await stage.run(_ctx())

    assert isinstance(outcome, NotDeployed) and outcome.reason.startswith("bad_version_url")


async def test_a_pull_request_that_is_not_merged_has_no_commit_to_check() -> None:
    outcome = await _stage(_Github(GREEN, merged=False, sha=None), _factory(), _http()).run(_ctx())

    assert outcome == NotDeployed(reason="no_merge_commit")


async def test_an_item_without_a_pull_request_fails() -> None:
    outcome = await _stage(_Github(GREEN), _factory(), _http()).run(_ctx(pr_number=None))

    assert outcome == Failed(reason="no_pull_request")


async def test_a_deployed_app_that_is_down_is_waited_for_with_the_reason_then_fails_at_the_deadline() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    def http() -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(down))

    github, factory = _Github(GREEN), _factory(version_url=f"{APP}/version")
    waiting = await _stage(github, factory, http).run(_ctx())

    assert isinstance(waiting, NotYet)
    assert waiting.waiting_for.startswith("the deployed app is not answering yet")
    assert "/healthz" in waiting.waiting_for

    failed = await _stage(github, factory, http, now=NOW + timedelta(seconds=3600)).run(_ctx(waiting))
    assert isinstance(failed, NotDeployed)
    assert failed.reason.startswith("deploy_not_confirmed: the deployed app is not answering yet")


async def test_the_app_coming_back_up_with_the_new_commit_is_deployed() -> None:
    state = {"up": False}

    def handle(request: httpx.Request) -> httpx.Response:
        if not state["up"]:
            return httpx.Response(502, text="bad gateway")
        return httpx.Response(200, text=SHA)

    def http() -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handle))

    github, factory = _Github(GREEN), _factory(version_url=f"{APP}/version")
    waiting = await _stage(github, factory, http).run(_ctx())
    assert isinstance(waiting, NotYet) and "not answering" in waiting.waiting_for

    state["up"] = True
    outcome = await _stage(github, factory, http, now=NOW + timedelta(seconds=60)).run(_ctx(waiting))
    assert isinstance(outcome, Deployed) and outcome.head_sha == SHA
