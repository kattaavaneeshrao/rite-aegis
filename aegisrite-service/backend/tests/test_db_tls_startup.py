"""PostgreSQL over the network needs TLS in production: the app refuses to start without it
(SEC-A fix B), and says so in the log elsewhere."""

import pytest

from app.core.config import Settings
from tests.test_db_url import _settings as _base


def _settings(**extra: object) -> Settings:
    # The suite points DATABASE_URL at its test database; these tests choose their own host.
    return _base(**({"DATABASE_URL": None} | extra))


def _production(**extra: object) -> Settings:
    return _settings(
        app_env="production",
        session_secret="s" * 40,
        kb_jwt_secret="k" * 40,
        postgres_password="a-real-looking-secret",
        admin_initial_password="a-real-looking-admin-password",
        **extra,
    )


@pytest.mark.parametrize("host", ["db.example.com", "150.136.76.109"])
def test_production_refuses_an_unencrypted_remote_database(host: str) -> None:
    with pytest.raises(ValueError, match="without TLS"):
        _production(postgres_host=host, postgres_sslmode="disable")


@pytest.mark.parametrize("mode", ["allow", "prefer"])
def test_a_mode_that_may_fall_back_to_no_tls_counts_as_none(mode: str) -> None:
    settings = _settings(postgres_host="db.example.com").model_copy(
        update={"postgres_sslmode": mode}
    )
    assert settings.database_tls_problem is not None


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "::1", "database"])
def test_production_accepts_an_unencrypted_local_database(host: str) -> None:
    settings = _production(postgres_host=host, postgres_sslmode="disable")
    assert settings.database_tls_problem is None


def test_production_accepts_a_remote_database_with_tls() -> None:
    settings = _production(postgres_host="db.example.com", postgres_sslmode="verify-full")
    assert settings.database_tls_problem is None


def test_database_url_host_counts_when_it_is_set() -> None:
    settings = _settings(DATABASE_URL="postgresql+asyncpg://u:p@db.example.com:5432/aegis")
    assert settings.database_tls_problem is not None


def test_outside_production_it_is_only_a_warning(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core import logging as app_logging

    remote = _settings(postgres_host="db.example.com", postgres_sslmode="disable")
    assert remote.database_tls_problem is not None  # built, not refused
    monkeypatch.setattr(app_logging, "settings", remote)
    with caplog.at_level("WARNING", logger="app.startup"):
        app_logging.warn_if_database_unencrypted()
    assert "without TLS" in caplog.text
