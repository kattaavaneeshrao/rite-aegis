"""sandboxd's settings and its command: it refuses to start with fixtures enabled in production."""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from aegis_sdlc.cli import app
from aegis_sdlc.core.config import SandboxdSettings, get_sandboxd_settings

IMAGES = '{"workspace": "sdlc-workspace:1", "python": "python:3.12-slim"}'
ENV = {
    "SDLC_APP_ENV": "local",
    "SDLC_SANDBOX_TOKEN": "a-token-of-sufficient-length",
    "SDLC_SANDBOX_IMAGES": IMAGES,
}


def _env(monkeypatch: pytest.MonkeyPatch, **overrides: str) -> None:
    for name, value in {**ENV, **overrides}.items():
        monkeypatch.setenv(name, value)
    get_sandboxd_settings.cache_clear()


def test_defaults_match_the_story(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    settings = SandboxdSettings()
    assert settings.sandbox_images["python"] == "python:3.12-slim"
    assert settings.sandbox_ws_network == "sdlc-sb-ws"
    assert settings.sandbox_deps_network == "sdlc-sb-deps"
    assert settings.sandbox_ws_proxy == "http://sdlc-egress-ws:3128"
    assert settings.sandbox_deps_proxy == "http://sdlc-egress-deps:3128"
    assert settings.sandbox_allow_fixtures is False
    assert settings.sandbox_max_workspaces == 10
    assert settings.sandbox_run_timeout_max == 3600


def test_fixtures_are_refused_in_production(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch, SDLC_APP_ENV="production", SDLC_SANDBOX_ALLOW_FIXTURES="true")
    with pytest.raises(ValidationError, match="false in production"):
        SandboxdSettings()
    _env(monkeypatch, SDLC_APP_ENV="test", SDLC_SANDBOX_ALLOW_FIXTURES="true")
    assert SandboxdSettings().sandbox_allow_fixtures is True


@pytest.mark.parametrize(
    "overrides",
    [
        {"SDLC_SANDBOX_TOKEN": "short"},
        {"SDLC_SANDBOX_IMAGES": '{"python": "python:3.12-slim"}'},
        {"SDLC_SANDBOX_IMAGES": '{"workspace": "w:latest"}'},
        {"SDLC_SANDBOX_DEPS_NETWORK": "sdlc-sb-ws"},
        {"SDLC_SANDBOX_MAX_WORKSPACES": "0"},
    ],
)
def test_invalid_settings_are_refused(monkeypatch: pytest.MonkeyPatch, overrides: dict[str, str]) -> None:
    _env(monkeypatch, **overrides)
    with pytest.raises(ValidationError):
        SandboxdSettings()


def test_the_command_exits_without_leaking_the_token(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch, SDLC_APP_ENV="production", SDLC_SANDBOX_ALLOW_FIXTURES="true")
    result = CliRunner().invoke(app, ["sandboxd"])
    assert result.exit_code == 1
    assert "sandbox_allow_fixtures" in result.output
    assert ENV["SDLC_SANDBOX_TOKEN"] not in result.output


def test_the_command_serves_the_app_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    served: dict[str, object] = {}
    monkeypatch.setattr(
        "aegis_sdlc.cli.uvicorn.run", lambda target, **kwargs: served.update(target=target, **kwargs)
    )
    assert CliRunner().invoke(app, ["sandboxd", "--port", "9090"]).exit_code == 0
    assert served == {
        "target": "aegis_sdlc.sandbox.api:create_sandbox_app",
        "factory": True,
        "host": "0.0.0.0",  # noqa: S104
        "port": 9090,
    }
