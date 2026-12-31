"""The sandbox plane against a real Docker daemon, real Squid proxies and the real internet.

Run with `docker compose -f services/sdlc/docker-compose.sandbox-test.yml run --rm sandbox-test`.
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid

import httpx
import pytest

from aegis_sdlc.core.config import SandboxdSettings
from aegis_sdlc.sandbox import specs
from aegis_sdlc.sandbox.client import HttpSandboxClient, SandboxError
from aegis_sdlc.sandbox.docker_ops import DockerRuntime
from aegis_sdlc.sandbox.models import FixtureSource, RunRequest
from tests.sandbox.live.conftest import probe, wait_finished

pytestmark = pytest.mark.docker

IMAGE = "python:3.12.16-slim-trixie"

# prints the HTTP status through whatever proxy the environment names, or the failure
FETCH = """
import sys, urllib.request
try:
    print("OK", urllib.request.urlopen("{url}", timeout=30).status)
except Exception as exc:
    print("FAIL", exc)
    sys.exit(1)
"""
FETCH_WITHOUT_PROXY = FETCH.replace(
    "urllib.request.urlopen(", "urllib.request.build_opener(urllib.request.ProxyHandler({})).open("
)
# a raw connection to an address, which only a route (not DNS or a proxy) could carry
CONNECT = """
import socket, sys
try:
    socket.create_connection(("1.1.1.1", 443), timeout=8).close()
    print("CONNECTED")
except OSError as exc:
    print("FAIL", exc)
    sys.exit(1)
"""
# the process's view of its own confinement
CONFINEMENT = """
import asyncio
import os
print("uid", os.getuid())
for line in open("/proc/self/status"):
    if line.startswith(("NoNewPrivs", "CapEff", "CapBnd")):
        print(line.strip())
for path in ("/", "/etc", "/usr"):
    try:
        open(os.path.join(path, "probe"), "w")
        print("WRITABLE", path)
    except OSError:
        print("READONLY", path)
"""


def _fetch(url: str) -> str:
    return FETCH.replace("{url}", url)


def _deps_probe(cfg: SandboxdSettings, workspace: uuid.UUID, script: str) -> specs.ContainerSpec:
    run_id = uuid.uuid4().hex[:12]
    return specs.deps_container(
        cfg, workspace, run_id, "work", IMAGE, 'python -c "$PROBE"', {"PROBE": script}
    )


def _run_probe(workspace: uuid.UUID, script: str, *, command: str | None = None) -> specs.ContainerSpec:
    run_id = uuid.uuid4().hex[:12]
    return specs.run_container(
        workspace, run_id, "work", IMAGE, command or 'python -c "$PROBE"', {"PROBE": script}
    )


def _snapshot(runtime: DockerRuntime, spec: specs.ContainerSpec, workspace: uuid.UUID) -> specs.VolumeSpec:
    run_id = spec.labels[specs.LABEL_RUN]
    volume = specs.snapshot_volume(workspace, run_id)
    runtime.create_volume(volume)
    return volume


def _in_ws(runtime: DockerRuntime, workspace: uuid.UUID, script: str) -> tuple[int, str]:
    outcome = runtime.exec_argv(
        specs.ws_container_name(workspace),
        ["python3", "-c", script],
        stdin=None,
        env={},
        timeout_s=60,
        stdout_cap=65536,
        stderr_cap=65536,
    )
    return outcome.exit_code, outcome.stdout.decode() + outcome.stderr.decode()


def _probe_with_snapshot(
    runtime: DockerRuntime, workspace: uuid.UUID, spec: specs.ContainerSpec
) -> tuple[int | None, str]:
    volume = _snapshot(runtime, spec, workspace)
    try:
        return probe(runtime, spec)
    finally:
        runtime.remove_volume(volume.name)


# ---- sandboxd itself -------------------------------------------------------------------------


async def test_lifecycle_leaves_nothing_behind(
    sandbox: HttpSandboxClient, docker_runtime: DockerRuntime
) -> None:
    workspace_id = uuid.uuid4()
    selector = specs.workspace_selector(workspace_id)
    await sandbox.create_workspace(workspace_id)
    await sandbox.create_workspace(workspace_id)
    try:
        assert workspace_id in [w.workspace_id for w in await sandbox.list_workspaces()]
        result = await sandbox.exec_tool(workspace_id, "ping", [])
        assert (result.exit_code, result.stdout, result.stderr) == (0, "pong\n", "")
        version = await sandbox.exec_tool(workspace_id, "version", [], stdin="piped input")
        assert version.stdout.startswith("aegis-ws ")
        assert [c.kind for c in docker_runtime.list_containers(selector)] == ["ws"]
        assert sorted(docker_runtime.list_volumes(selector)) == sorted(
            [f"sdlc-ws-{workspace_id}", f"sdlc-deps-base-{workspace_id}", f"sdlc-deps-work-{workspace_id}"]
        )
    finally:
        await sandbox.delete_workspace(workspace_id)
    await sandbox.delete_workspace(workspace_id)
    assert docker_runtime.list_containers(selector) == []
    assert docker_runtime.list_volumes(selector) == []
    assert workspace_id not in [w.workspace_id for w in await sandbox.list_workspaces()]


async def test_sandboxd_rejects_missing_and_wrong_tokens() -> None:
    url = os.environ["SDLC_SANDBOX_URL"]
    async with httpx.AsyncClient(base_url=url) as http:
        assert (await http.get("/v1/workspaces")).status_code == 401
        assert (await http.get("/v1/workspaces", headers={"Authorization": "Bearer nope"})).status_code == 401
        assert (await http.get("/healthz")).status_code == 200


async def test_exec_unknown_tool_and_workspace(sandbox: HttpSandboxClient, workspace: uuid.UUID) -> None:
    with pytest.raises(SandboxError) as exc:
        await sandbox.exec_tool(uuid.uuid4(), "ping", [])
    assert exc.value.code == "workspace_not_found"
    with pytest.raises(SandboxError) as unknown:
        await sandbox.fetch(workspace, FixtureSource(name="no-such-fixture"))
    assert unknown.value.code == "fixture_not_found"


# ---- confinement and networks ----------------------------------------------------------------


def test_ws_container_is_confined(docker_runtime: DockerRuntime, workspace: uuid.UUID) -> None:
    code, out = _in_ws(docker_runtime, workspace, CONFINEMENT)
    assert code == 0, out
    assert "uid 10001" in out
    assert "NoNewPrivs:\t1" in out
    assert "CapEff:\t0000000000000000" in out
    assert "READONLY /" in out and "READONLY /etc" in out and "READONLY /usr" in out


def test_ws_reaches_github_through_its_proxy_only(
    docker_runtime: DockerRuntime, workspace: uuid.UUID
) -> None:
    code, out = _in_ws(docker_runtime, workspace, _fetch("https://github.com"))
    assert (code, out.strip()) == (0, "OK 200")
    code, out = _in_ws(docker_runtime, workspace, _fetch("https://pypi.org"))
    assert code == 1 and "403" in out
    code, out = _in_ws(docker_runtime, workspace, FETCH_WITHOUT_PROXY.replace("{url}", "https://github.com"))
    assert code == 1 and "OK" not in out
    code, out = _in_ws(docker_runtime, workspace, CONNECT)
    assert code == 1 and "unreachable" in out.lower()


def test_deps_reaches_package_mirrors_only(
    docker_runtime: DockerRuntime, cfg: SandboxdSettings, workspace: uuid.UUID
) -> None:
    code, out = _probe_with_snapshot(
        docker_runtime, workspace, _deps_probe(cfg, workspace, _fetch("https://pypi.org/simple/"))
    )
    assert (code, out.strip()) == (0, "OK 200")
    code, out = _probe_with_snapshot(
        docker_runtime, workspace, _deps_probe(cfg, workspace, _fetch("https://github.com"))
    )
    assert code == 1 and "403" in out
    # plain HTTP to an allowed mirror is refused too: a package fetched without TLS could be swapped
    code, out = _probe_with_snapshot(
        docker_runtime, workspace, _deps_probe(cfg, workspace, _fetch("http://pypi.org/simple/"))
    )
    assert code == 1 and "403" in out
    code, out = _probe_with_snapshot(docker_runtime, workspace, _deps_probe(cfg, workspace, CONNECT))
    assert code == 1 and "unreachable" in out.lower()


def test_run_container_has_no_network_and_is_confined(
    docker_runtime: DockerRuntime, workspace: uuid.UUID
) -> None:
    for script in (_fetch("https://pypi.org"), _fetch("https://github.com"), CONNECT):
        code, out = _probe_with_snapshot(docker_runtime, workspace, _run_probe(workspace, script))
        assert code == 1 and "OK" not in out and "CONNECTED" not in out

    code, out = _probe_with_snapshot(docker_runtime, workspace, _run_probe(workspace, CONFINEMENT))
    assert code == 0, out
    assert "uid 10001" in out  # `id -u` in the story; the same fact read in-process
    assert "NoNewPrivs:\t1" in out and "CapEff:\t0000000000000000" in out
    assert "READONLY /\n" in out

    code, out = _probe_with_snapshot(
        docker_runtime,
        workspace,
        _run_probe(workspace, "", command="id -u; touch /x 2>/dev/null; echo rc=$?"),
    )
    assert out.splitlines()[0] == "10001"
    assert "rc=1" in out

    code, out = _probe_with_snapshot(
        docker_runtime, workspace, _run_probe(workspace, "", command="touch /deps/x; echo rc=$?")
    )
    assert "Read-only file system" in out and "rc=1" in out


# ---- fetch and runs --------------------------------------------------------------------------


async def test_fixture_run_returns_the_junit_file(
    sandbox: HttpSandboxClient, docker_runtime: DockerRuntime, workspace: uuid.UUID
) -> None:
    fetched = await sandbox.fetch(workspace, FixtureSource(name="python-tiny"))
    assert len(fetched.base_commit) == 40
    request = RunRequest(
        side="work",
        image="python",
        install="pip install --target /deps/site pytest",
        test="PYTHONPATH=/deps/site:/src python -m pytest -q -p no:cacheprovider --junitxml=/src/report.xml",
        timeout_s=300,
        result_globs=["report.xml"],
    )
    run_id = await sandbox.start_run(workspace, request)
    status = await wait_finished(sandbox, run_id)
    assert status.error is None, status
    assert (status.phase, status.install_exit_code, status.exit_code, status.timed_out) == (
        "done",
        0,
        0,
        False,
    )
    assert "4 passed" in status.output_tail
    assert [f.path for f in status.result_files] == ["report.xml"]
    assert 'tests="4"' in status.result_files[0].content and "<failure" not in status.result_files[0].content
    # the snapshot volume and every run container are gone; the workspace's own resources remain
    assert docker_runtime.list_volumes(specs.run_selector(run_id)) == []
    assert docker_runtime.list_containers(specs.run_selector(run_id)) == []
    assert sorted(docker_runtime.list_volumes(specs.workspace_selector(workspace))) == sorted(
        [f"sdlc-ws-{workspace}", f"sdlc-deps-base-{workspace}", f"sdlc-deps-work-{workspace}"]
    )


def _tree(runtime: DockerRuntime, workspace: uuid.UUID, side: str) -> str:
    outcome = runtime.exec_argv(
        specs.ws_container_name(workspace),
        ["sh", "-c", f"cd /ws/{side} && find . -path ./.git -prune -o -type f -exec sha256sum {{}} + | sort"],
        stdin=None,
        env={},
        timeout_s=60,
        stdout_cap=65536,
        stderr_cap=65536,
    )
    assert outcome.exit_code == 0
    return outcome.stdout.decode()


async def test_tests_cannot_change_the_workspace(
    sandbox: HttpSandboxClient, docker_runtime: DockerRuntime, workspace: uuid.UUID
) -> None:
    await sandbox.fetch(workspace, FixtureSource(name="python-tiny"))
    before = {side: _tree(docker_runtime, workspace, side) for side in ("base", "work")}
    assert "tiny.py" in before["work"]
    vandal = RunRequest(
        side="work",
        image="python",
        test="rm -f /src/tiny.py; echo tampered > /src/new.txt; ls -A /src > /src/listing.txt; exit 3",
        timeout_s=60,
        result_globs=["listing.txt"],
    )
    status = await wait_finished(sandbox, await sandbox.start_run(workspace, vandal), 120)
    assert (status.exit_code, status.error) == (3, None)
    listing = status.result_files[0].content.split()
    assert "test_tiny.py" in listing and ".git" not in listing  # a copy without .git
    assert "tiny.py" not in listing
    after = {side: _tree(docker_runtime, workspace, side) for side in ("base", "work")}
    assert after == before


async def test_snapshot_excludes_git_and_sdlc(
    sandbox: HttpSandboxClient, docker_runtime: DockerRuntime, workspace: uuid.UUID
) -> None:
    await sandbox.fetch(workspace, FixtureSource(name="python-tiny"))
    docker_runtime.exec_argv(
        specs.ws_container_name(workspace),
        ["mkdir", "-p", "/ws/work/.sdlc", "/ws/work/sub/.sdlc"],
        stdin=None, env={}, timeout_s=30, stdout_cap=1024, stderr_cap=1024,
    )  # fmt: skip
    request = RunRequest(
        side="work",
        image="python",
        test="find /src -name '.sdlc' -o -name '.git' > /src/found.txt; ls -A /src > /src/top.txt",
        timeout_s=60,
        result_globs=["found.txt", "top.txt"],
    )
    status = await wait_finished(sandbox, await sandbox.start_run(workspace, request), 120)
    files = {f.path: f.content for f in status.result_files}
    assert files["found.txt"].split() == ["/src/sub/.sdlc"]  # only the top-level .sdlc is left out
    assert ".git" not in files["top.txt"].split()


async def test_a_run_that_sleeps_is_killed_at_its_timeout(
    sandbox: HttpSandboxClient, docker_runtime: DockerRuntime, workspace: uuid.UUID
) -> None:
    await sandbox.fetch(workspace, FixtureSource(name="python-tiny"))
    started = time.monotonic()
    run_id = await sandbox.start_run(
        workspace, RunRequest(side="base", image="python", test="sleep 600", timeout_s=10)
    )
    status = await wait_finished(sandbox, run_id, 120)
    assert (status.phase, status.timed_out, status.exit_code, status.error) == ("done", True, None, None)
    assert time.monotonic() - started < 90
    assert docker_runtime.list_containers(specs.run_selector(run_id)) == []
    assert docker_runtime.list_volumes(specs.run_selector(run_id)) == []


async def test_a_failing_install_stops_before_the_tests(
    sandbox: HttpSandboxClient, workspace: uuid.UUID
) -> None:
    await sandbox.fetch(workspace, FixtureSource(name="python-tiny"))
    request = RunRequest(
        side="work", image="python", install="exit 7", test="echo should-not-run", timeout_s=30
    )
    status = await wait_finished(sandbox, await sandbox.start_run(workspace, request), 120)
    assert (status.phase, status.install_exit_code, status.exit_code) == ("install", 7, None)
    assert "should-not-run" not in status.output_tail


async def test_deleting_a_workspace_mid_run_removes_everything(
    sandbox: HttpSandboxClient, docker_runtime: DockerRuntime
) -> None:
    workspace_id = uuid.uuid4()
    await sandbox.create_workspace(workspace_id)
    await sandbox.fetch(workspace_id, FixtureSource(name="python-tiny"))
    run_id = await sandbox.start_run(
        workspace_id, RunRequest(side="work", image="python", test="sleep 600", timeout_s=300)
    )
    for _ in range(60):
        if docker_runtime.list_containers({**specs.run_selector(run_id), specs.LABEL_KIND: "run"}):
            break
        await asyncio.sleep(0.5)
    await sandbox.delete_workspace(workspace_id)
    status = await wait_finished(sandbox, run_id, 60)
    assert status.error is not None
    for _ in range(60):  # the run's own cleanup may still be removing a volume
        if not docker_runtime.list_volumes(specs.workspace_selector(workspace_id)):
            break
        await asyncio.sleep(0.5)
    assert docker_runtime.list_containers(specs.workspace_selector(workspace_id)) == []
    assert docker_runtime.list_volumes(specs.workspace_selector(workspace_id)) == []
