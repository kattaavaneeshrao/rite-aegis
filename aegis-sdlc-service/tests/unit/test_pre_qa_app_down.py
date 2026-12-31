"""Pre QA when the deployed app is down: the probe, the sandbox run on the deployed commit, and each way it ends.

An app that does not answer is never "not reproduced": it is a code issue (the same commit crashes the same way), an
environment issue (the same commit starts fine) or, when the code cannot be run, a code-level pass that ends in a
reproduction or a question for a person.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from aegis_sdlc.agents.pre_qa import stage as pre_qa
from aegis_sdlc.agents.pre_qa.app_down import (
    likely_causes,
    not_runnable_reason,
    same_failure,
    startup_request,
    startup_result,
)
from aegis_sdlc.agents.pre_qa.stage import PreQaFinish, PreQaStage
from aegis_sdlc.ai.work_context import WorkContext
from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import Stage
from aegis_sdlc.integrations.app_http import AppProfile
from aegis_sdlc.integrations.app_probe import Probe, commit_from_version, probe_app
from aegis_sdlc.pipeline import stage_audit as audit_module
from aegis_sdlc.pipeline.base import StageContext, WorkItemSnapshot
from aegis_sdlc.pipeline.outcomes import Failed, NeedsInfo, NotReproduced, Reproduced, StageOutcome
from aegis_sdlc.sandbox.client import SandboxError, SandboxUnavailable
from aegis_sdlc.sandbox.models import FixtureSource, GitSource, ResultFile, RunStatus
from aegis_sdlc.workspace.models import RepoPolicy
from aegis_sdlc.workspace.preview import PreviewProfile
from aegis_sdlc.workspace.tools import WorkspaceTools
from tests.fakes.sandbox import SEED_COMMIT, FakeSandboxClient
from tests.planqa_helpers import TREE, LoopCall, ScriptedLoop

APP_URL = "https://app.example.test"
DEPLOYED = "abcdef0123456789abcdef0123456789abcdef01"
RECORDED = "1111111111111111111111111111111111111111"
TRACE = (
    "Traceback (most recent call last):\n"
    '  File "/app/shop/total.py", line 2, in compute_total\n'
    "    return sum(i.price for i in items[:-1])\n"
    "ValueError: cart is empty\n"
)


def _profile(version_url: str | None = None) -> AppProfile:
    return AppProfile(url=APP_URL, version_url=version_url, write_allowed=False, auth_env=None)


def _preview() -> PreviewProfile:
    return PreviewProfile(
        image="python-3.12",
        install="pip install -r requirements.txt",
        start="python app.py",
        url="http://127.0.0.1:8000",
        paths=["/healthz"],
    )


def _status(state: str, log: str = "", **extra: object) -> RunStatus:
    """A finished startup run as the sandbox reports it."""
    base = ".sdlc-results/appdown"
    return RunStatus(
        status="finished",
        phase="done",
        exit_code=0,
        result_files=[
            ResultFile(path=f"{base}/startup.json", content=json.dumps({"state": state, **extra})),
            ResultFile(path=f"{base}/app.log", content=log),
        ],
    )


class _Env:
    """`AppDownEnv` over plain values."""

    def __init__(
        self,
        *,
        preview: PreviewProfile | None = None,
        recorded: str | None = None,
        base: str | None = SEED_COMMIT,
        source: GitSource | FixtureSource | None = None,
    ) -> None:
        self._preview = preview
        self._recorded = recorded
        self._base = base
        self._source = source
        self.sources: list[str] = []
        self.restored: list[str] = []

    async def preview_profile(self, work_item_id: uuid.UUID) -> PreviewProfile | None:
        return self._preview

    async def last_deployed_sha(self, work_item_id: uuid.UUID) -> str | None:
        return self._recorded

    async def base_commit(self, work_item_id: uuid.UUID) -> str | None:
        return self._base

    async def git_source(self, work_item_id: uuid.UUID, ref: str) -> GitSource | FixtureSource | None:
        self.sources.append(ref)
        if isinstance(self._source, GitSource):
            return GitSource(url=self._source.url, ref=ref)
        return self._source

    async def set_base_commit(self, work_item_id: uuid.UUID, commit: str) -> None:
        self.restored.append(commit)


class _Sandbox(FakeSandboxClient):
    """Records what is fetched, and can refuse fetches."""

    def __init__(self) -> None:
        super().__init__()
        self.fetched: list[str] = []
        self.refuse_fetch_of: set[str] = set()
        self.unavailable_fetch_of: set[str] = set()

    async def fetch(self, workspace_id: uuid.UUID, source: GitSource | FixtureSource):  # type: ignore[no-untyped-def]
        ref = source.ref if isinstance(source, GitSource) else source.name
        self.fetched.append(ref)
        if ref in self.unavailable_fetch_of:
            raise SandboxUnavailable("sandboxd is down")
        if ref in self.refuse_fetch_of:
            raise SandboxError("fetch_failed", "no such commit", 502)
        return await super().fetch(workspace_id, source)


def _ctx(check: str = "the shop starts and totals are right") -> StageContext:
    item = WorkItemSnapshot(
        id=uuid.uuid4(),
        client_id="aegis",
        incident_id="INC-9",
        diagnosis_id="DIAG-9",
        plan_id="PLAN-9",
        repo_full_name="acme/shop",
        base_branch="main",
        acceptance_check=check,
        reproducible=None,
        branch_name=None,
        pr_number=None,
        pr_url=None,
    )
    return StageContext(stage=Stage.PRE_QA, stage_run_id=uuid.uuid4(), attempt=1, round=1, work_item=item)


@pytest.fixture
def sandbox() -> Iterator[_Sandbox]:
    fake = _Sandbox()
    try:
        yield fake
    finally:
        fake.close()


@pytest.fixture(autouse=True)
def no_database(monkeypatch: pytest.MonkeyPatch) -> None:
    records: list[str] = []

    async def record(*args: object, **kwargs: object) -> None:
        if "decision" in kwargs:
            records.append(str(kwargs["decision"]))

    monkeypatch.setattr(audit_module, "record", record)
    monkeypatch.setattr(pre_qa, "log_prompt", record)
    monkeypatch.setattr(pre_qa, "ensure_workspace", record)


class _Rig:
    def __init__(self, sandbox: _Sandbox, tmp_path: Path) -> None:
        self.sandbox = sandbox
        self.settings = Settings(
            database_url="postgresql+asyncpg://u:p@db/aegis_sdlc",
            redis_url="redis://redis:6379/0",
            signing_key_file=tmp_path / "k.pem",
            app_env="test",
            aegis_base_url="http://aegis.test",
        )
        self.app_requests: list[httpx.Request] = []
        self.app_handler: Any = self._refused

    @staticmethod
    def _refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    def app_http(self) -> httpx.AsyncClient:
        def handle(request: httpx.Request) -> httpx.Response:
            self.app_requests.append(request)
            response: httpx.Response = self.app_handler(request)
            return response

        return httpx.AsyncClient(transport=httpx.MockTransport(handle))

    def tools(self, work_item_id: uuid.UUID) -> WorkspaceTools:
        return WorkspaceTools(self.sandbox, work_item_id, RepoPolicy())

    async def run(
        self,
        env: _Env,
        *scripts: Any,
        evidence: list[str] | None = None,
        profile: AppProfile | None = None,
        runs: list[RunStatus] | None = None,
    ) -> tuple[StageOutcome, ScriptedLoop, StageContext]:
        class Source:
            async def fetch(self, item: WorkItemSnapshot) -> WorkContext:
                return WorkContext(incident="INC-9: shop does not start", evidence=evidence or [TRACE])

        async def profile_source(ctx: StageContext) -> AppProfile | None:
            return profile or _profile()

        self.sandbox.run_queue.extend(runs or [])
        loop = ScriptedLoop(*scripts)
        stage = PreQaStage(
            loop,
            self.sandbox,
            None,  # type: ignore[arg-type]
            self.tools,
            self.settings,
            Source(),
            profile_source,
            None,
            self.app_http,
            env,
        )
        ctx = _ctx()
        await self.sandbox.create_workspace(ctx.work_item.id)
        self.sandbox.seed(ctx.work_item.id, TREE)
        return await stage.run(ctx), loop, ctx


@pytest.fixture
def rig(sandbox: _Sandbox, tmp_path: Path) -> _Rig:
    return _Rig(sandbox, tmp_path)


# --- the probe ---


async def _probe(handler: Any, profile: AppProfile | None = None) -> Probe:
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        return await probe_app(profile or _profile(), http)


async def test_refused_connections_and_5xx_everywhere_mean_down() -> None:
    def refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    down = await _probe(refused)
    assert not down.up and "could not be reached" in down.detail and "/healthz" in down.detail

    broken = await _probe(lambda request: httpx.Response(502, text="bad gateway"))
    assert not broken.up and "answered 502" in broken.detail


async def test_any_answer_below_500_means_up() -> None:
    def front_page_missing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404) if request.url.path == "/" else httpx.Response(503)

    assert (await _probe(front_page_missing)).up  # a 404 is an answer: the app is serving
    only_health = await _probe(lambda r: httpx.Response(200 if r.url.path == "/health" else 500))
    assert only_health.up and only_health.detail == "GET /health answered 200"


async def test_a_5xx_version_page_can_still_name_the_commit() -> None:
    probe = await _probe(
        lambda request: httpx.Response(500, text=f"build {DEPLOYED[:9]} crashed"),
        _profile(version_url=f"{APP_URL}/version"),
    )
    assert not probe.up
    assert commit_from_version(probe.version_text) == DEPLOYED[:9]


def test_commit_from_version_takes_the_longest_hex_word() -> None:
    assert commit_from_version(f"v1.2 {DEPLOYED}\n") == DEPLOYED
    assert commit_from_version("unknown") is None
    assert commit_from_version(None) is None


# --- the run request and its result ---


def test_the_startup_run_starts_the_app_on_base_and_collects_two_files() -> None:
    request = startup_request(_preview(), 300)
    assert request.side == "base" and request.image == "python-3.12" and request.timeout_s == 300
    assert request.install == "pip install -r requirements.txt"
    assert "python app.py" in request.test and "http://127.0.0.1:8000/healthz" in request.test
    assert request.result_globs == [".sdlc-results/appdown/startup.json", ".sdlc-results/appdown/app.log"]


def test_startup_results() -> None:
    started = startup_result(_status("started", "listening", status=200))
    assert started.state == "started" and "200" in started.detail

    crashed = startup_result(_status("crashed", TRACE, alive=0, exit_code=1, status=0))
    assert (
        crashed.state == "crashed" and "exited with code 1" in crashed.detail and "ValueError" in crashed.log
    )

    stuck = startup_result(_status("crashed", "", alive=1, exit_code=-1, status=503))
    assert stuck.state == "crashed" and "never answered" in stuck.detail

    install = startup_result(RunStatus(status="finished", phase="install", install_exit_code=1))
    assert install.state == "not_runnable" and "installing" in install.detail

    assert (
        startup_result(RunStatus(status="finished", phase="done", error="image missing")).state
        == "not_runnable"
    )
    assert startup_result(RunStatus(status="finished", phase="done", exit_code=0)).state == "not_runnable"


def test_the_startup_log_is_redacted() -> None:
    secret = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
    result = startup_result(_status("crashed", f"token {secret}", alive=0, exit_code=1, status=0))
    assert secret not in result.log


# --- comparing the failures ---


def test_the_same_error_class_or_frame_file_is_the_same_failure() -> None:
    assert same_failure([TRACE], "ValueError: cart is empty")
    assert not same_failure([TRACE], "KeyError: 'x'\n")  # both name classes, they differ
    assert same_failure(["boom at app.py:12"], 'File "/work/app.py", line 12\nboom')  # no classes: frames
    assert not same_failure(["it just stopped"], "different")


def test_crashes_that_say_nothing_about_the_code() -> None:
    assert "service" in (not_runnable_reason("psycopg2.OperationalError: connection refused") or "")
    assert "setting" in (not_runnable_reason("KeyError: 'DATABASE_URL'") or "")
    assert not_runnable_reason(TRACE) is None


def test_likely_causes_read_the_log_lines() -> None:
    assert any("memory" in c for c in likely_causes(["container exit code 137, OOMKilled"]))
    assert any("setting or secret" in c for c in likely_causes(["KeyError: 'PAYMENTS_URL'"]))
    assert any("certificate" in c for c in likely_causes(["x509: certificate has expired"]))
    assert likely_causes(["nothing useful"])[0].startswith("the logs show no code error")


# --- the stage: the sandbox settles it ---


async def test_the_same_crash_in_the_sandbox_is_a_code_issue_without_the_model(rig: _Rig) -> None:
    env = _Env(preview=_preview(), recorded=SEED_COMMIT)
    outcome, loop, _ = await rig.run(env, runs=[_status("crashed", TRACE, alive=0, exit_code=1, status=0)])

    assert isinstance(outcome, Reproduced) and outcome.cause == "code"
    assert outcome.reproduced_on == "sandbox (app down)"
    assert loop.calls == []  # nothing for the model to decide: no NOT_REPRODUCIBLE path exists
    assert "ValueError" in outcome.error_signature and "total.py" in outcome.error_signature
    texts = [(c.text, c.read_only_checkable) for c in outcome.acceptance_criteria]
    assert texts == [
        ("The app starts and answers its health check", True),
        ("the shop starts and totals are right", False),
    ]
    assert outcome.app_down is not None
    assert outcome.app_down.started_in_sandbox is False
    assert outcome.app_down.deployed_commit == SEED_COMMIT
    assert "last deployment" in (outcome.app_down.commit_source or "")
    assert "does not answer" in outcome.steps[0] and "same error" in outcome.steps[2]
    # the sandbox ran the app on base with the repository's run profile
    ((_, request),) = rig.sandbox.run_requests
    assert request.side == "base" and "python app.py" in request.test


async def test_starting_fine_at_the_same_commit_is_an_environment_issue(rig: _Rig) -> None:
    evidence = ["KeyError: 'PAYMENTS_URL' while starting the app", "restart loop"]
    env = _Env(preview=_preview(), recorded=SEED_COMMIT)
    outcome, loop, _ = await rig.run(
        env, runs=[_status("started", "listening", status=200)], evidence=evidence
    )

    assert isinstance(outcome, Reproduced) and outcome.cause == "environment"
    assert outcome.reproduced_on == "sandbox (app down)" and loop.calls == []
    assert outcome.app_down is not None and outcome.app_down.started_in_sandbox is True
    assert any("setting or secret" in cause for cause in outcome.app_down.likely_causes)
    assert outcome.suggested_fix is not None and "setting or secret" in outcome.suggested_fix
    assert SEED_COMMIT[:12] in outcome.summary and "starts and answers" in outcome.summary
    assert "PAYMENTS_URL" in outcome.evidence


async def test_the_commit_comes_from_the_version_page_first_and_is_fetched_then_restored(
    rig: _Rig, sandbox: _Sandbox
) -> None:
    rig.app_handler = lambda request: httpx.Response(500, text=f"commit {DEPLOYED}")
    env = _Env(
        preview=_preview(),
        recorded=RECORDED,
        source=GitSource(url="https://github.com/acme/shop", ref="main"),
    )
    outcome, _, _ = await rig.run(
        env,
        runs=[_status("started", "ok", status=200)],
        profile=_profile(version_url=f"{APP_URL}/version"),
    )

    assert isinstance(outcome, Reproduced) and outcome.app_down is not None
    assert outcome.app_down.deployed_commit == DEPLOYED
    assert outcome.app_down.commit_source == "the app's version URL"
    # the workspace went to the deployed commit for the run and back to the base branch afterwards
    assert sandbox.fetched == [DEPLOYED, "main"]
    assert env.sources == [DEPLOYED, "main"] and env.restored == [SEED_COMMIT]


async def test_the_last_recorded_deploy_then_the_base_head_are_the_fallbacks(
    rig: _Rig, sandbox: _Sandbox
) -> None:
    env = _Env(
        preview=_preview(),
        recorded=RECORDED,
        source=GitSource(url="https://github.com/acme/shop", ref="main"),
    )
    outcome, _, _ = await rig.run(env, runs=[_status("started", "ok", status=200)])
    assert isinstance(outcome, Reproduced) and outcome.app_down is not None
    assert outcome.app_down.deployed_commit == RECORDED and sandbox.fetched == [RECORDED, "main"]

    bare = _Env(preview=_preview())
    outcome, _, _ = await rig.run(bare, runs=[_status("started", "ok", status=200)])
    assert isinstance(outcome, Reproduced) and outcome.app_down is not None
    assert outcome.app_down.deployed_commit == SEED_COMMIT
    assert "head of the base branch" in (outcome.app_down.commit_source or "")


async def test_a_commit_that_cannot_be_fetched_falls_back_to_the_base_head(
    rig: _Rig, sandbox: _Sandbox
) -> None:
    sandbox.refuse_fetch_of = {RECORDED}
    env = _Env(
        preview=_preview(),
        recorded=RECORDED,
        source=GitSource(url="https://github.com/acme/shop", ref="main"),
    )
    outcome, _, _ = await rig.run(env, runs=[_status("started", "ok", status=200)])

    assert isinstance(outcome, Reproduced) and outcome.app_down is not None
    assert outcome.app_down.deployed_commit == SEED_COMMIT
    assert "could not be fetched" in outcome.app_down.sandbox_result
    assert env.restored == []  # the workspace never moved


async def test_a_workspace_that_cannot_be_restored_fails_the_stage(rig: _Rig, sandbox: _Sandbox) -> None:
    sandbox.refuse_fetch_of = {"main"}
    env = _Env(
        preview=_preview(),
        recorded=RECORDED,
        source=GitSource(url="https://github.com/acme/shop", ref="main"),
    )
    outcome, _, _ = await rig.run(env, runs=[_status("started", "ok", status=200)])
    assert outcome == Failed(reason="pre_qa_workspace_not_restored")


async def test_a_workspace_restore_that_finds_the_sandbox_unavailable_fails_the_stage(
    rig: _Rig, sandbox: _Sandbox
) -> None:
    sandbox.unavailable_fetch_of = {"main"}
    env = _Env(
        preview=_preview(),
        recorded=RECORDED,
        source=GitSource(url="https://github.com/acme/shop", ref="main"),
    )
    outcome, _, _ = await rig.run(env, runs=[_status("started", "ok", status=200)])
    assert outcome == Failed(reason="pre_qa_workspace_not_restored")


# --- the stage: the code-level pass ---


def _finish(**update: object) -> PreQaFinish:
    data: dict[str, object] = {
        "outcome": "reproduced",
        "cause": "code",
        "summary": "compute_total drops the last item and raises on an empty cart",
        "steps": ["read shop/total.py compute_total", "the coding agent writes a test with an empty cart"],
        "evidence": "File shop/total.py line 2 matches the trace",
        "error_signature": "ValueError at total.py",
        "acceptance_criteria": [{"text": "an empty cart gives 0", "read_only_checkable": False}],
    }
    return PreQaFinish.model_validate({**data, **update})


async def test_without_a_run_profile_the_model_maps_the_trace_and_the_mode_is_recorded(rig: _Rig) -> None:
    async def script(call: LoopCall) -> None:
        assert "app_request" not in call.tools and "view" in call.tools
        blocks = {b.label: b.text for b in call.prompts.context}
        assert "does not answer" in blocks["app-down"] and "no preview/run profile" in blocks["app-down"]
        assert (
            "NOT_REPRODUCIBLE" not in call.prompts.task
            and "Never answer `not_reproduced`" in call.prompts.task
        )
        assert await call.finish(_finish()) is None

    outcome, _, _ = await rig.run(_Env(preview=None), script)

    assert isinstance(outcome, Reproduced) and outcome.cause == "code"
    assert outcome.reproduced_on == "code (app down, not runnable)"
    assert outcome.app_down is not None and outcome.app_down.started_in_sandbox is None
    assert outcome.acceptance_criteria[0].text == "The app starts and answers its health check"
    assert outcome.acceptance_criteria[0].read_only_checkable and len(outcome.acceptance_criteria) == 2
    assert rig.sandbox.run_requests == []


async def test_a_model_that_cannot_map_it_asks_a_person(rig: _Rig) -> None:
    async def script(call: LoopCall) -> None:
        finish = PreQaFinish(outcome="needs_info", question="Which service crashes: the API or the worker?")
        assert await call.finish(finish) is None

    outcome, _, _ = await rig.run(_Env(preview=None), script)

    assert outcome == NeedsInfo(question="Which service crashes: the API or the worker?")


async def test_not_reproduced_is_turned_into_a_question_when_the_app_is_down(rig: _Rig) -> None:
    async def script(call: LoopCall) -> None:
        finish = PreQaFinish(outcome="not_reproduced", reason="the frames match no code in the repository")
        assert await call.finish(finish) is None

    outcome, _, _ = await rig.run(_Env(preview=None), script)

    assert isinstance(outcome, NeedsInfo) and not isinstance(outcome, NotReproduced)
    assert "the frames match no code" in outcome.question and "down" in outcome.question


async def test_a_crash_that_needs_services_the_sandbox_lacks_goes_to_the_code_level_pass(rig: _Rig) -> None:
    log = "psycopg2.OperationalError: connection refused (db:5432)\nValueError: cart is empty"

    async def script(call: LoopCall) -> None:
        blocks = {b.label: b.text for b in call.prompts.context}
        assert "needs a service" in blocks["app-down"]
        assert await call.finish(_finish()) is None

    env = _Env(preview=_preview())
    outcome, loop, _ = await rig.run(
        env, script, runs=[_status("crashed", log, alive=0, exit_code=1, status=0)]
    )

    assert isinstance(outcome, Reproduced) and outcome.reproduced_on == "code (app down, not runnable)"
    assert len(loop.calls) == 1


async def test_a_different_crash_goes_to_the_code_level_pass_with_the_log(rig: _Rig) -> None:
    async def script(call: LoopCall) -> None:
        blocks = {b.label: b.text for b in call.prompts.context}
        assert "not (clearly) like the incident says" in blocks["app-down"]
        assert "ImportError: no module named flask" in blocks["app-down"]
        finish = PreQaFinish(
            outcome="needs_info", question="The sandbox fails on an import: is the deployed image different?"
        )
        assert await call.finish(finish) is None

    env = _Env(preview=_preview())
    outcome, _, _ = await rig.run(
        env,
        script,
        runs=[_status("crashed", "ImportError: no module named flask", alive=0, exit_code=1, status=0)],
    )
    assert isinstance(outcome, NeedsInfo)


async def test_an_install_failure_or_a_refused_run_is_not_runnable(rig: _Rig) -> None:
    async def asks(call: LoopCall) -> None:
        assert "installing" in {b.label: b.text for b in call.prompts.context}["app-down"]
        assert (
            await call.finish(PreQaFinish(outcome="needs_info", question="Is the registry reachable?"))
            is None
        )

    install = RunStatus(status="finished", phase="install", install_exit_code=1)
    outcome, _, _ = await rig.run(_Env(preview=_preview()), asks, runs=[install])
    assert isinstance(outcome, NeedsInfo)

    async def refused(*args: object, **kwargs: object) -> str:
        raise SandboxError("unknown_image", "no such image", 422)

    rig.sandbox.start_run = refused  # type: ignore[method-assign]

    async def asks_again(call: LoopCall) -> None:
        assert (
            "image is not one the sandbox can run"
            in {b.label: b.text for b in call.prompts.context}["app-down"]
        )
        assert (
            await call.finish(PreQaFinish(outcome="needs_info", question="Which image runs this app?"))
            is None
        )

    outcome, _, _ = await rig.run(_Env(preview=_preview()), asks_again)
    assert isinstance(outcome, NeedsInfo)


async def test_an_unavailable_sandbox_at_startup_is_not_runnable(rig: _Rig) -> None:
    async def unavailable(*args: object, **kwargs: object) -> str:
        raise SandboxUnavailable("sandboxd is down")

    rig.sandbox.start_run = unavailable  # type: ignore[method-assign]

    async def asks(call: LoopCall) -> None:
        assert "the sandbox was not available" in {b.label: b.text for b in call.prompts.context}["app-down"]
        assert await call.finish(PreQaFinish(outcome="needs_info", question="Is the sandbox up?")) is None

    outcome, _, _ = await rig.run(_Env(preview=_preview()), asks)
    assert isinstance(outcome, NeedsInfo)


async def test_an_app_that_answers_takes_the_normal_path_and_never_touches_the_sandbox(rig: _Rig) -> None:
    rig.app_handler = lambda request: httpx.Response(200, text="ok")

    async def script(call: LoopCall) -> None:
        assert "app_request" in call.tools
        assert (
            await call.finish(PreQaFinish(outcome="not_reproduced", reason="GET /total returned 12")) is None
        )

    outcome, _, _ = await rig.run(_Env(preview=_preview()), script)

    assert isinstance(outcome, NotReproduced)
    assert rig.sandbox.run_requests == []
