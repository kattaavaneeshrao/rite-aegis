"""The `aegis-ws` tool CLI and the fake client that stands in for sandboxd in other stories' tests."""

from __future__ import annotations

import subprocess
import sys
import uuid
from pathlib import Path

import pytest

import aegis_ws
from aegis_sdlc.sandbox.client import SandboxClient, SandboxError
from aegis_sdlc.sandbox.models import WS_TOOLS, FixtureSource, RunRequest
from tests.fakes.sandbox import SEED_COMMIT, FakeSandboxClient

SCRIPT = Path(aegis_ws.__file__)


def test_the_tool_list_matches_the_cli() -> None:
    assert set(aegis_ws.COMMANDS) == WS_TOOLS


def test_ping_and_version() -> None:
    root = Path("/nonexistent")
    assert aegis_ws.run(["ping"], "", root) == (0, "pong\n", "")
    assert aegis_ws.run(["version", "ignored"], "", root) == (0, f"aegis-ws {aegis_ws.VERSION}\n", "")


@pytest.mark.parametrize("argv", [[], ["rm"], ["--help"]])
def test_unknown_subcommands_exit_2(argv: list[str]) -> None:
    code, out, err = aegis_ws.run(argv, "")
    assert (code, out) == (2, "")
    assert err.startswith("usage: aegis-ws")


def test_script_runs_as_a_process() -> None:
    done = subprocess.run(  # noqa: S603 our own script
        [sys.executable, str(SCRIPT), "ping"], capture_output=True, text=True, input="", check=False
    )
    assert (done.returncode, done.stdout) == (0, "pong\n")
    bad = subprocess.run(  # noqa: S603 our own script
        [sys.executable, str(SCRIPT), "nope"], capture_output=True, text=True, input="", check=False
    )
    assert bad.returncode == 2


async def test_fake_client_is_a_sandbox_client(fake_sandbox: FakeSandboxClient) -> None:
    client: SandboxClient = fake_sandbox
    wid = uuid.uuid4()
    await client.create_workspace(wid)
    await client.create_workspace(wid)
    assert [w.workspace_id for w in await client.list_workspaces()] == [wid]

    result = await client.exec_tool(wid, "ping", [])
    assert (result.exit_code, result.stdout) == (0, "pong\n")
    assert (await client.exec_tool(wid, "version", ["x"], stdin="in")).stdout.startswith("aegis-ws")

    with pytest.raises(SandboxError) as exc:
        await client.exec_tool(wid, "sh", [])
    assert (exc.value.code, exc.value.status_code) == ("validation_error", 422)

    with pytest.raises(SandboxError) as unfetched:
        await client.fetch(wid, FixtureSource(name="python-tiny"))
    assert unfetched.value.code == "fetch_failed"
    fake_sandbox.seed(wid, {"pkg/mod.py": "x = 1\n"})
    assert (await client.fetch(wid, FixtureSource(name="python-tiny"))).base_commit == SEED_COMMIT
    for side in ("base", "work"):
        assert (fake_sandbox.workspace_dir(wid) / side / "pkg" / "mod.py").read_text() == "x = 1\n"

    request = RunRequest(side="work", image="python", test="pytest", timeout_s=60)
    run_id = await client.start_run(wid, request)
    assert (await client.get_run(run_id)).exit_code == 0
    assert fake_sandbox.run_requests == [(wid, request)]
    with pytest.raises(SandboxError):
        await client.get_run("missing")

    await client.delete_workspace(wid)
    await client.delete_workspace(wid)
    assert await client.list_workspaces() == []
    assert not fake_sandbox.workspace_dir(wid).exists()


async def test_fake_client_refuses_missing_workspaces_and_the_limit(fake_sandbox: FakeSandboxClient) -> None:
    missing = uuid.uuid4()
    request = RunRequest(side="base", image="python", test="t", timeout_s=10)
    for call in (
        fake_sandbox.exec_tool(missing, "ping", []),
        fake_sandbox.fetch(missing, FixtureSource(name="x")),
        fake_sandbox.start_run(missing, request),
    ):
        with pytest.raises(SandboxError) as exc:
            await call
        assert exc.value.code == "workspace_not_found"
    await fake_sandbox.create_workspace(uuid.uuid4())
    await fake_sandbox.create_workspace(uuid.uuid4())
    with pytest.raises(SandboxError) as full:
        await fake_sandbox.create_workspace(uuid.uuid4())
    assert full.value.code == "too_many_workspaces"
