"""Fixtures for the docker-marked suite: the real daemon, the real sandboxd over HTTP."""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator, Iterator

import pytest

from aegis_sdlc.core.config import SandboxdSettings
from aegis_sdlc.sandbox import specs
from aegis_sdlc.sandbox.client import HttpSandboxClient
from aegis_sdlc.sandbox.docker_ops import DockerRuntime
from aegis_sdlc.sandbox.models import RunStatus

MANAGED = {specs.LABEL_MANAGED: "true"}


@pytest.fixture(scope="session")
def cfg() -> SandboxdSettings:
    return SandboxdSettings()


@pytest.fixture(scope="session")
def docker_runtime() -> Iterator[DockerRuntime]:
    runtime = DockerRuntime()
    yield runtime
    # whatever a test left behind is a bug in the code under test, so fail loudly after cleaning up
    containers = runtime.list_containers(MANAGED)
    volumes = runtime.list_volumes(MANAGED)
    for container in containers:
        runtime.remove_container(container.name)
    for volume in volumes:
        runtime.remove_volume(volume)
    assert [c.name for c in containers] == []
    assert volumes == []


@pytest.fixture
async def sandbox() -> AsyncIterator[HttpSandboxClient]:
    client = HttpSandboxClient(os.environ["SDLC_SANDBOX_URL"], os.environ["SDLC_SANDBOX_TOKEN"])
    try:
        yield client
    finally:
        await client.aclose()


@pytest.fixture
async def workspace(sandbox: HttpSandboxClient, docker_runtime: DockerRuntime) -> AsyncIterator[uuid.UUID]:
    workspace_id = uuid.uuid4()
    await sandbox.create_workspace(workspace_id)
    try:
        yield workspace_id
    finally:
        await sandbox.delete_workspace(workspace_id)
        selector = specs.workspace_selector(workspace_id)
        assert docker_runtime.list_containers(selector) == []
        assert docker_runtime.list_volumes(selector) == []


async def wait_finished(sandbox: HttpSandboxClient, run_id: str, seconds: int = 300) -> RunStatus:
    for _ in range(seconds * 2):
        status = await sandbox.get_run(run_id)
        if status.status == "finished":
            return status
        await asyncio.sleep(0.5)
    raise AssertionError(f"run {run_id} did not finish in {seconds}s")


def probe(runtime: DockerRuntime, spec: specs.ContainerSpec, timeout_s: int = 90) -> tuple[int | None, str]:
    """Run a one-off container from a spec to the end; return its exit code and output."""
    runtime.start_container(spec)
    try:
        result = runtime.wait_container(spec.name, timeout_s)
        return result.exit_code, runtime.logs_tail(spec.name, 65536)
    finally:
        runtime.remove_container(spec.name)
