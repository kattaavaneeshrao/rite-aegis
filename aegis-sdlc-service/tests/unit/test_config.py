from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from aegis_sdlc.core.config import Settings

REQUIRED = {
    "SDLC_DATABASE_URL": "postgresql+asyncpg://u:p@db/aegis_sdlc",
    "SDLC_REDIS_URL": "redis://redis:6379/0",
    "SDLC_SIGNING_KEY_FILE": "/run/keys/sdlc.pem",
    "SDLC_APP_ENV": "local",
    "SDLC_AEGIS_BASE_URL": "http://localhost:8000",
}


def _env(monkeypatch: pytest.MonkeyPatch, **overrides: str) -> None:
    for name, value in {**REQUIRED, **overrides}.items():
        monkeypatch.setenv(name, value)


def test_defaults_match_the_story(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    settings = Settings()
    assert settings.signing_key_id == "sdlc-1"
    assert settings.service_id == "aegis-sdlc"
    assert settings.token_max_lifetime_seconds == 60
    assert settings.clock_skew_seconds == 30
    assert settings.jwks_cache_seconds == 300
    assert settings.daily_work_item_limit == 20
    assert settings.open_prs_per_repo_limit == 5
    assert settings.concurrent_work_items == 2
    assert settings.max_rounds == 3
    assert settings.stage_timeout_seconds == 1800
    assert settings.needs_info_remind_hours == 24
    assert settings.needs_info_timeout_hours == 72
    assert settings.ci_timeout_hours == 6
    assert settings.signing_key_file == Path("/run/keys/sdlc.pem")


def test_secrets_are_not_shown_in_repr(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    assert "u:p@db" not in repr(Settings())


@pytest.mark.parametrize("missing", sorted(REQUIRED))
def test_required_settings_have_no_default(monkeypatch: pytest.MonkeyPatch, missing: str) -> None:
    _env(monkeypatch)
    monkeypatch.delenv(missing)
    with pytest.raises(ValidationError):
        Settings()


def test_sync_database_driver_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch, SDLC_DATABASE_URL="postgresql://u:p@db/aegis_sdlc")
    with pytest.raises(ValidationError, match="asyncpg"):
        Settings()


def test_unknown_environment_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch, SDLC_APP_ENV="staging")
    with pytest.raises(ValidationError):
        Settings()


def test_aegis_url_must_be_http(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch, SDLC_AEGIS_BASE_URL="ftp://aegis")
    with pytest.raises(ValidationError, match="http"):
        Settings()


def test_aegis_url_must_be_https_in_production(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch, SDLC_APP_ENV="production", SDLC_AEGIS_BASE_URL="http://aegis")
    with pytest.raises(ValidationError, match="https in production"):
        Settings()
    _env(monkeypatch, SDLC_APP_ENV="production", SDLC_AEGIS_BASE_URL="https://aegis")
    assert Settings().aegis_base_url == "https://aegis"


def test_fixture_sources_and_policy_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    settings = Settings()
    assert (settings.max_files_changed, settings.max_lines_changed, settings.sandbox_allow_fixtures) == (
        8,
        400,
        False,
    )
    _env(
        monkeypatch,
        SDLC_SANDBOX_ALLOW_FIXTURES="true",
        SDLC_MAX_FILES_CHANGED="3",
        SDLC_MAX_LINES_CHANGED="50",
    )
    custom = Settings()
    assert (custom.max_files_changed, custom.max_lines_changed, custom.sandbox_allow_fixtures) == (
        3,
        50,
        True,
    )
    _env(
        monkeypatch,
        SDLC_APP_ENV="production",
        SDLC_AEGIS_BASE_URL="https://aegis",
        SDLC_SANDBOX_ALLOW_FIXTURES="true",
    )
    with pytest.raises(ValidationError, match="sandbox_allow_fixtures"):
        Settings()


@pytest.mark.parametrize(
    "name",
    [
        "SDLC_STAGE_TIMEOUT_SECONDS",
        "SDLC_NEEDS_INFO_REMIND_HOURS",
        "SDLC_NEEDS_INFO_TIMEOUT_HOURS",
        "SDLC_CI_TIMEOUT_HOURS",
    ],
)
def test_timeouts_must_be_positive(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    _env(monkeypatch, **{name: "0"})
    with pytest.raises(ValidationError):
        Settings()


def test_the_reminder_must_come_before_the_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch, SDLC_NEEDS_INFO_REMIND_HOURS="72", SDLC_NEEDS_INFO_TIMEOUT_HOURS="72")
    with pytest.raises(ValidationError, match="less than"):
        Settings()
