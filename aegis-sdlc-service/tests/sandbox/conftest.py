"""Fixtures for the sandbox unit tests, which run on a fake runtime."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr

from aegis_sdlc.core.config import SandboxdSettings
from aegis_sdlc.sandbox.api import create_sandbox_app
from aegis_sdlc.sandbox.client import HttpSandboxClient
from tests.fakes.docker import FakeRuntime
from tests.fakes.sandbox import FakeSandboxClient

TOKEN = "unit-test-sandbox-token"
IMAGES = {"workspace": "sdlc-workspace:test", "python": "python:3.12.16-slim-trixie"}


@pytest.fixture
def sandbox_settings() -> SandboxdSettings:
    return SandboxdSettings(
        app_env="test",
        sandbox_token=SecretStr(TOKEN),
        sandbox_images=IMAGES,
        sandbox_allow_fixtures=True,
        sandbox_max_workspaces=2,
        sandbox_run_timeout_max=600,
    )


@pytest.fixture
def runtime() -> FakeRuntime:
    return FakeRuntime()


@pytest.fixture
def sandbox_app(sandbox_settings: SandboxdSettings, runtime: FakeRuntime) -> FastAPI:
    return create_sandbox_app(sandbox_settings, runtime)


@pytest.fixture
async def client(sandbox_app: FastAPI) -> AsyncIterator[HttpSandboxClient]:
    http = HttpSandboxClient("http://sandboxd.test", TOKEN, transport=httpx.ASGITransport(app=sandbox_app))
    try:
        yield http
    finally:
        await http.aclose()


@pytest.fixture
def workspace_id() -> uuid.UUID:
    return uuid.uuid4()


@pytest.fixture
def fake_sandbox() -> Iterator[FakeSandboxClient]:
    fake = FakeSandboxClient(max_workspaces=2)
    try:
        yield fake
    finally:
        fake.close()
