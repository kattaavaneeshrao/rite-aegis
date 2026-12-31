"""sandboxd's behaviour through its HTTP API and the real client, on a fake container runtime."""

from __future__ import annotations

import asyncio
import json
import time
import uuid

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aegis_sdlc.core.config import SandboxdSettings
from aegis_sdlc.sandbox import specs
from aegis_sdlc.sandbox.api import create_sandbox_app
from aegis_sdlc.sandbox.client import HttpSandboxClient, SandboxError, SandboxUnavailable
from aegis_sdlc.sandbox.docker_ops import DockerError, ExecOutcome, WaitResult
from aegis_sdlc.sandbox.models import FixtureSource, GitSource, RunRequest, RunStatus
from tests.fakes.docker import FakeRuntime, collected, ok
from tests.sandbox.conftest import TOKEN


def _run_request(**overrides: object) -> RunRequest:
    fields: dict[str, object] = {
        "side": "work",
        "image": "python",
        "install": "pip install pytest",
        "test": "pytest",
        "timeout_s": 60,
        "result_globs": ["report.xml"],
    }
    return RunRequest.model_validate({**fields, **overrides})


async def _finished(client: HttpSandboxClient, run_id: str) -> RunStatus:
    for _ in range(200):
        status = await client.get_run(run_id)
        if status.status == "finished":
            return status
        await asyncio.sleep(0.02)
    raise AssertionError("the run did not finish")


# ---- auth and envelope -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "header", [None, "", "Bearer", "Bearer wrong-token-value-xx", f"Basic {TOKEN}", TOKEN]
)
async def test_requests_without_the_token_are_401(sandbox_app: FastAPI, header: str | None) -> None:
    headers = {} if header is None else {"Authorization": header}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=sandbox_app), base_url="http://s") as http:
        for method, path in (
            ("GET", "/v1/workspaces"),
            ("GET", "/v1/runs/x"),
            ("DELETE", f"/v1/workspaces/{uuid.uuid4()}"),
        ):
            response = await http.request(method, path, headers=headers)
            assert response.status_code == 401
            assert response.json()["error"]["code"] == "unauthorized"
        post = await http.post("/v1/workspaces", json={"workspace_id": str(uuid.uuid4())}, headers=headers)
        assert post.status_code == 401


async def test_healthz_needs_no_token(sandbox_app: FastAPI) -> None:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=sandbox_app), base_url="http://s") as http:
        response = await http.get("/healthz")
    assert response.json() == {"success": True, "data": {"status": "ok"}, "error": None}


async def test_invalid_body_is_a_422_envelope(sandbox_app: FastAPI) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=sandbox_app),
        base_url="http://s",
        headers={"Authorization": f"Bearer {TOKEN}"},
    ) as http:
        response = await http.post(
            f"/v1/workspaces/{uuid.uuid4()}/fetch",
            json={"source": {"kind": "git", "url": "http://github.com/a/b", "ref": "m"}},
        )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


async def test_lifespan_checks_docker_and_networks(
    sandbox_settings: SandboxdSettings, runtime: FakeRuntime
) -> None:
    with TestClient(create_sandbox_app(sandbox_settings, runtime)) as http:
        assert http.get("/healthz").status_code == 200
    assert runtime.networks == {"sdlc-sb-ws": True, "sdlc-sb-deps": True}


async def test_start_refuses_a_network_with_a_route_out(sandbox_settings: SandboxdSettings) -> None:
    runtime = FakeRuntime(networks={"sdlc-sb-ws": False})
    with (
        pytest.raises(DockerError, match="not internal"),
        TestClient(create_sandbox_app(sandbox_settings, runtime)),
    ):
        pass


async def test_start_fails_when_docker_is_down(sandbox_settings: SandboxdSettings) -> None:
    with (
        pytest.raises(DockerError),
        TestClient(create_sandbox_app(sandbox_settings, FakeRuntime(unreachable=True))),
    ):
        pass


async def test_docker_failures_become_an_unavailable_error(
    client: HttpSandboxClient, runtime: FakeRuntime, workspace_id: uuid.UUID
) -> None:
    runtime.fail_start_for = "sdlc-ws-"
    with pytest.raises(SandboxUnavailable):
        await client.create_workspace(workspace_id)
    assert runtime.containers == {} and runtime.volumes == {}  # a failed create leaves nothing behind


# ---- workspaces ------------------------------------------------------------------------------


async def test_create_list_delete_leaves_nothing(
    client: HttpSandboxClient, runtime: FakeRuntime, workspace_id: uuid.UUID
) -> None:
    await client.create_workspace(workspace_id)
    await client.create_workspace(workspace_id)  # idempotent
    listed = await client.list_workspaces()
    assert [(w.workspace_id, w.state) for w in listed] == [(workspace_id, "running")]
    assert set(runtime.volumes) == {
        f"sdlc-ws-{workspace_id}",
        f"sdlc-deps-base-{workspace_id}",
        f"sdlc-deps-work-{workspace_id}",
    }
    assert [s.name for s in runtime.started] == [
        f"sdlc-init-base-{workspace_id}",
        f"sdlc-init-work-{workspace_id}",
        f"sdlc-ws-{workspace_id}",
    ]
    assert list(runtime.containers) == [f"sdlc-ws-{workspace_id}"]  # the init helper is gone

    await client.delete_workspace(workspace_id)
    await client.delete_workspace(workspace_id)  # idempotent
    assert runtime.containers == {} and runtime.volumes == {}
    assert await client.list_workspaces() == []


async def test_workspace_limit(client: HttpSandboxClient) -> None:
    first, second, third = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await client.create_workspace(first)
    await client.create_workspace(second)
    with pytest.raises(SandboxError) as exc:
        await client.create_workspace(third)
    assert (exc.value.code, exc.value.status_code) == ("too_many_workspaces", 409)
    await client.create_workspace(first)  # an existing one is not counted against the limit again
    await client.delete_workspace(first)
    await client.create_workspace(third)


async def test_a_stopped_workspace_container_is_replaced(
    client: HttpSandboxClient, runtime: FakeRuntime, workspace_id: uuid.UUID
) -> None:
    await client.create_workspace(workspace_id)
    old = runtime.containers[f"sdlc-ws-{workspace_id}"]
    runtime.containers[old.name] = specs.ContainerSpec(
        name=old.name, image=old.image, entrypoint=("true",), command=(), network_mode=old.network_mode,
        mounts=old.mounts, environment=old.environment, labels=old.labels,
    )  # fmt: skip
    await client.create_workspace(workspace_id)
    assert runtime.containers[old.name].entrypoint == ("sleep", "infinity")


async def test_unknown_workspace_is_404(client: HttpSandboxClient) -> None:
    for call in (
        client.exec_tool(uuid.uuid4(), "ping", []),
        client.fetch(uuid.uuid4(), FixtureSource(name="python-tiny")),
        client.start_run(uuid.uuid4(), _run_request()),
    ):
        with pytest.raises(SandboxError) as exc:
            await call
        assert (exc.value.code, exc.value.status_code) == ("workspace_not_found", 404)


# ---- exec ------------------------------------------------------------------------------------


async def test_exec_runs_argv_never_a_shell(
    client: HttpSandboxClient, runtime: FakeRuntime, workspace_id: uuid.UUID
) -> None:
    await client.create_workspace(workspace_id)
    runtime.exec_handler = lambda name, argv, stdin, env: ExecOutcome(3, b"out", b"err")
    result = await client.exec_tool(
        workspace_id, "ping", ["a b", "$(id)", "; rm -rf /"], stdin="hello", timeout_s=7
    )
    assert (result.exit_code, result.stdout, result.stderr) == (3, "out", "err")
    name, argv, stdin, env = runtime.execs[-1]
    assert name == f"sdlc-ws-{workspace_id}"
    assert argv == ["timeout", "-s", "KILL", "7", "aegis-ws", "ping", "a b", "$(id)", "; rm -rf /"]
    assert stdin == b"hello"
    assert env == {}


async def test_exec_refuses_tools_outside_the_list(
    client: HttpSandboxClient, workspace_id: uuid.UUID
) -> None:
    await client.create_workspace(workspace_id)
    with pytest.raises(SandboxError) as exc:
        await client.exec_tool(workspace_id, "sh", ["-c", "id"])
    assert exc.value.code == "validation_error"


async def test_exec_timeout_is_a_504(
    client: HttpSandboxClient, runtime: FakeRuntime, workspace_id: uuid.UUID
) -> None:
    from aegis_sdlc.sandbox.docker_ops import ExecTimeout

    def hang(name: str, argv: object, stdin: object, env: object) -> ExecOutcome:
        raise ExecTimeout("late")

    await client.create_workspace(workspace_id)
    runtime.exec_handler = hang
    with pytest.raises(SandboxError) as exc:
        await client.exec_tool(workspace_id, "ping", [])
    assert (exc.value.code, exc.value.status_code) == ("exec_timeout", 504)


# ---- fetch -----------------------------------------------------------------------------------


async def test_git_fetch_keeps_the_token_on_one_exec_and_out_of_argv(
    client: HttpSandboxClient, runtime: FakeRuntime, workspace_id: uuid.UUID
) -> None:
    def handler(name: str, argv: object, stdin: object, env: object) -> ExecOutcome:
        return ok("c0ffee\n") if "rev-parse" in list(argv) else ok()  # type: ignore[call-overload]

    await client.create_workspace(workspace_id)
    runtime.exec_handler = handler
    source = GitSource(url="https://github.com/acme/shop.git", ref="fix/x", token="ghs_secret")
    result = await client.fetch(workspace_id, source)
    assert result.base_commit == "c0ffee"
    verbs = {"clone", "fetch", "checkout", "rev-parse", "cp", "rm"}

    def verb(argv: list[str]) -> str:
        return next(a for a in argv if a in verbs)

    # the token is in the environment of the clone and the fetch, and of no other exec
    assert [verb(e[1]) for e in runtime.execs if "AEGIS_GIT_TOKEN" in e[3]] == ["clone", "fetch"]
    assert all(e[3]["GIT_ASKPASS"] == "/usr/local/bin/aegis-git-askpass" for e in runtime.execs if e[3])
    assert [verb(e[1]) for e in runtime.execs] == ["rm", "clone", "fetch", "checkout", "rev-parse", "cp"]
    assert all("ghs_secret" not in " ".join(e[1]) for e in runtime.execs)
    clone = next(e[1] for e in runtime.execs if verb(e[1]) == "clone")
    assert clone[-3:] == ["--", "https://github.com/acme/shop.git", "/ws/base"]
    assert "core.hooksPath=/dev/null" in clone
    assert next(e[1] for e in runtime.execs if verb(e[1]) == "fetch")[-2:] == ["origin", "fix/x"]
    assert runtime.execs[-1][1][-3:] == ["-a", "/ws/base", "/ws/work"]


async def test_failed_fetch_redacts_the_token(
    client: HttpSandboxClient, runtime: FakeRuntime, workspace_id: uuid.UUID
) -> None:
    await client.create_workspace(workspace_id)
    runtime.exec_handler = lambda name, argv, stdin, env: ExecOutcome(
        128, b"", b"fatal: auth failed ghs_secret"
    )
    source = GitSource(url="https://github.com/acme/shop", ref="main", token="ghs_secret")
    with pytest.raises(SandboxError) as exc:
        await client.fetch(workspace_id, source)
    assert exc.value.code == "fetch_failed"
    assert "ghs_secret" not in exc.value.message


async def test_fixture_fetch(
    client: HttpSandboxClient, runtime: FakeRuntime, workspace_id: uuid.UUID
) -> None:
    def handler(name: str, argv: object, stdin: object, env: object) -> ExecOutcome:
        return ok("abc123\n") if "rev-parse" in list(argv) else ok()  # type: ignore[call-overload]

    await client.create_workspace(workspace_id)
    runtime.exec_handler = handler
    assert (await client.fetch(workspace_id, FixtureSource(name="python-tiny"))).base_commit == "abc123"
    assert any("/opt/fixtures/python-tiny.tar" in e[1] for e in runtime.execs)


async def test_unknown_fixture_is_404(
    client: HttpSandboxClient, runtime: FakeRuntime, workspace_id: uuid.UUID
) -> None:
    await client.create_workspace(workspace_id)
    runtime.exec_handler = lambda name, argv, stdin, env: ok(exit_code=1)
    with pytest.raises(SandboxError) as exc:
        await client.fetch(workspace_id, FixtureSource(name="missing"))
    assert (exc.value.code, exc.value.status_code) == ("fixture_not_found", 404)


async def test_fixtures_are_refused_unless_enabled(
    sandbox_settings: SandboxdSettings, runtime: FakeRuntime, workspace_id: uuid.UUID
) -> None:
    app = create_sandbox_app(sandbox_settings.model_copy(update={"sandbox_allow_fixtures": False}), runtime)
    http = HttpSandboxClient("http://s", TOKEN, transport=httpx.ASGITransport(app=app))
    await http.create_workspace(workspace_id)
    with pytest.raises(SandboxError) as exc:
        await http.fetch(workspace_id, FixtureSource(name="python-tiny"))
    assert (exc.value.code, exc.value.status_code) == ("fixtures_disabled", 403)
    await http.aclose()


# ---- runs ------------------------------------------------------------------------------------


async def test_run_lifecycle_and_cleanup(
    client: HttpSandboxClient, runtime: FakeRuntime, workspace_id: uuid.UUID
) -> None:
    report = [{"path": "report.xml", "content": "<testsuite/>"}]
    runtime.exec_handler = lambda name, argv, stdin, env: collected(report)
    runtime.logs = "x" * 100_000 + "ALL PASSED"
    await client.create_workspace(workspace_id)
    run_id = await client.start_run(workspace_id, _run_request(env={"TZ": "UTC"}))
    status = await _finished(client, run_id)

    assert (status.phase, status.install_exit_code, status.exit_code, status.timed_out) == (
        "done",
        0,
        0,
        False,
    )
    assert status.error is None
    assert [(f.path, f.content) for f in status.result_files] == [("report.xml", "<testsuite/>")]
    assert status.output_tail.endswith("ALL PASSED") and len(status.output_tail) == 64 * 1024
    names = [s.name for s in runtime.started if run_id in s.name]
    assert names == [
        f"sdlc-copy-{run_id}",
        f"sdlc-deps-run-{run_id}",
        f"sdlc-run-{run_id}",
        f"sdlc-collect-{run_id}",
    ]
    # snapshot volume and every run container are gone; the workspace itself is untouched
    assert set(runtime.volumes) == {
        f"sdlc-ws-{workspace_id}",
        f"sdlc-deps-base-{workspace_id}",
        f"sdlc-deps-work-{workspace_id}",
    }
    assert list(runtime.containers) == [f"sdlc-ws-{workspace_id}"]
    assert next(s for s in runtime.started if s.name.startswith("sdlc-run-")).environment["TZ"] == "UTC"
    collect_argv = runtime.execs[-1][1]
    assert json.loads(collect_argv[3]) == ["report.xml"]


async def test_run_without_install_or_globs_skips_those_steps(
    client: HttpSandboxClient, runtime: FakeRuntime, workspace_id: uuid.UUID
) -> None:
    await client.create_workspace(workspace_id)
    run_id = await client.start_run(workspace_id, _run_request(install=None, result_globs=[]))
    status = await _finished(client, run_id)
    assert (status.install_exit_code, status.exit_code, status.result_files) == (None, 0, [])
    assert not [s for s in runtime.started if s.name.startswith(("sdlc-deps-run", "sdlc-collect"))]
    assert not runtime.execs


async def test_failing_install_skips_the_tests(
    client: HttpSandboxClient, runtime: FakeRuntime, workspace_id: uuid.UUID
) -> None:
    runtime.wait_results["sdlc-deps-run-"] = WaitResult(exit_code=1, timed_out=False)
    await client.create_workspace(workspace_id)
    status = await _finished(client, await client.start_run(workspace_id, _run_request()))
    assert (status.phase, status.install_exit_code, status.exit_code) == ("install", 1, None)
    assert not [s for s in runtime.started if s.name.startswith("sdlc-run-")]
    assert set(runtime.volumes) == {
        f"sdlc-ws-{workspace_id}",
        f"sdlc-deps-base-{workspace_id}",
        f"sdlc-deps-work-{workspace_id}",
    }


async def test_timed_out_tests_are_reported_and_results_still_collected(
    client: HttpSandboxClient, runtime: FakeRuntime, workspace_id: uuid.UUID
) -> None:
    runtime.wait_results["sdlc-run-"] = WaitResult(exit_code=None, timed_out=True)
    runtime.exec_handler = lambda name, argv, stdin, env: collected([])
    await client.create_workspace(workspace_id)
    status = await _finished(client, await client.start_run(workspace_id, _run_request()))
    assert (status.phase, status.exit_code, status.timed_out) == ("done", None, True)


async def test_run_that_cannot_start_reports_an_error_and_cleans_up(
    client: HttpSandboxClient, runtime: FakeRuntime, workspace_id: uuid.UUID
) -> None:
    await client.create_workspace(workspace_id)
    runtime.fail_start_for = "sdlc-run-"
    status = await _finished(client, await client.start_run(workspace_id, _run_request()))
    assert status.error == "the run could not be carried out"
    assert set(runtime.volumes) == {
        f"sdlc-ws-{workspace_id}",
        f"sdlc-deps-base-{workspace_id}",
        f"sdlc-deps-work-{workspace_id}",
    }
    assert list(runtime.containers) == [f"sdlc-ws-{workspace_id}"]


async def test_failed_snapshot_copy_is_an_error(
    client: HttpSandboxClient, runtime: FakeRuntime, workspace_id: uuid.UUID
) -> None:
    runtime.wait_results["sdlc-copy-"] = WaitResult(exit_code=1, timed_out=False)
    await client.create_workspace(workspace_id)
    status = await _finished(client, await client.start_run(workspace_id, _run_request()))
    assert status.error is not None and status.phase == "snapshot"


async def test_failed_collection_is_an_error(
    client: HttpSandboxClient, runtime: FakeRuntime, workspace_id: uuid.UUID
) -> None:
    runtime.exec_handler = lambda name, argv, stdin, env: ok(exit_code=1)
    await client.create_workspace(workspace_id)
    status = await _finished(client, await client.start_run(workspace_id, _run_request()))
    assert status.error is not None


async def test_deleting_the_workspace_cancels_its_runs(
    client: HttpSandboxClient, runtime: FakeRuntime, workspace_id: uuid.UUID
) -> None:
    release = asyncio.Event()
    entered = asyncio.Event()
    loop = asyncio.get_running_loop()

    def wait(name: str, timeout_s: int) -> WaitResult:
        if name.startswith("sdlc-run-"):
            loop.call_soon_threadsafe(entered.set)
            while not release.is_set():
                time.sleep(0.01)
        return WaitResult(exit_code=0, timed_out=False)

    runtime.wait_container = wait  # type: ignore[method-assign]
    await client.create_workspace(workspace_id)
    run_id = await client.start_run(workspace_id, _run_request(install=None, result_globs=["a"]))
    await asyncio.wait_for(entered.wait(), 5)
    await client.delete_workspace(workspace_id)
    loop.call_soon_threadsafe(release.set)
    status = await _finished(client, run_id)
    assert status.error == "the workspace was deleted"
    assert runtime.containers == {} and runtime.volumes == {}


async def test_run_rejections(client: HttpSandboxClient, workspace_id: uuid.UUID) -> None:
    await client.create_workspace(workspace_id)
    for overrides, code in (
        ({"image": "ruby"}, "unknown_image"),
        ({"image": "workspace"}, "unknown_image"),
        ({"timeout_s": 601}, "timeout_too_large"),
    ):
        with pytest.raises(SandboxError) as exc:
            await client.start_run(workspace_id, _run_request(**overrides))
        assert (exc.value.code, exc.value.status_code) == (code, 422)
    with pytest.raises(SandboxError) as missing:
        await client.get_run("nope")
    assert (missing.value.code, missing.value.status_code) == ("run_not_found", 404)


async def test_finished_runs_expire(
    client: HttpSandboxClient, sandbox_app: FastAPI, workspace_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    await client.create_workspace(workspace_id)
    run_id = await client.start_run(workspace_id, _run_request(install=None, result_globs=[]))
    await _finished(client, run_id)
    real = time.monotonic()
    monkeypatch.setattr("aegis_sdlc.sandbox.service.time.monotonic", lambda: real + 3601)
    with pytest.raises(SandboxError) as exc:
        await client.get_run(run_id)
    assert exc.value.code == "run_not_found"


# ---- client ----------------------------------------------------------------------------------


async def test_client_errors_when_sandboxd_is_unreachable() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    http = HttpSandboxClient("http://s", TOKEN, transport=httpx.MockTransport(refuse))
    with pytest.raises(SandboxUnavailable):
        await http.list_workspaces()
    await http.aclose()


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, text="not json"),
        httpx.Response(500, json={"success": False, "error": {"code": "internal_error", "message": "x"}}),
        httpx.Response(502, json={"success": False, "error": {"code": "docker_error", "message": "x"}}),
        httpx.Response(503, json={"success": False, "data": None}),
        httpx.Response(200, json={"success": True, "data": {"unexpected": 1}}),
    ],
)
async def test_client_maps_odd_answers_to_unavailable(response: httpx.Response) -> None:
    http = HttpSandboxClient("http://s", TOKEN, transport=httpx.MockTransport(lambda request: response))
    with pytest.raises(SandboxUnavailable):
        await http.get_run("x")
    await http.aclose()


async def test_client_validates_the_workspace_list() -> None:
    bad = httpx.Response(200, json={"success": True, "data": [{"nope": 1}]})
    http = HttpSandboxClient("http://s", TOKEN, transport=httpx.MockTransport(lambda request: bad))
    with pytest.raises(SandboxUnavailable):
        await http.list_workspaces()
    await http.aclose()


async def test_client_sends_the_token_and_the_real_git_token() -> None:
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"success": True, "data": {"base_commit": "abc"}})

    http = HttpSandboxClient("http://s", TOKEN, transport=httpx.MockTransport(answer))
    await http.fetch(uuid.uuid4(), GitSource(url="https://github.com/a/b", ref="main", token="ghs_real"))
    assert seen[0].headers["authorization"] == f"Bearer {TOKEN}"
    assert json.loads(seen[0].content)["source"]["token"] == "ghs_real"
    await http.aclose()


def test_client_from_settings(sandbox_settings: SandboxdSettings) -> None:
    from pydantic import SecretStr

    from aegis_sdlc.core.config import Settings

    base = {
        "database_url": SecretStr("postgresql+asyncpg://u:p@db/x"),
        "redis_url": SecretStr("redis://r/0"),
        "signing_key_file": "/k.pem",
        "app_env": "test",
        "aegis_base_url": "http://aegis.test",
    }
    with pytest.raises(ValueError, match="SDLC_SANDBOX_URL"):
        HttpSandboxClient.from_settings(Settings.model_validate(base))
    configured = Settings.model_validate(
        {**base, "sandbox_url": "http://sandboxd:8080", "sandbox_token": TOKEN}
    )
    assert isinstance(HttpSandboxClient.from_settings(configured), HttpSandboxClient)
    with pytest.raises(ValueError, match="http"):
        Settings.model_validate({**base, "sandbox_url": "ftp://x"})
