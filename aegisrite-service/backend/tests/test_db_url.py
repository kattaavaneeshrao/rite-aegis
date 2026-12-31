"""The database URL and the TLS settings for an external PostgreSQL (docs/external-database.md)."""

import ssl

import pytest
from pydantic import ValidationError
from sqlalchemy.engine import make_url

from app.core.config import Settings
from app.core.db_url import build_connect_args, build_database_url, build_ssl_context


def test_the_builtin_database_url_is_the_plain_one() -> None:
    url = build_database_url(
        user="aegis", password="pw", host="database", port=5432, database="aegis"
    )
    assert url == "postgresql+asyncpg://aegis:pw@database:5432/aegis"


def test_a_password_with_reserved_characters_survives_the_round_trip() -> None:
    password = "p@ss:w/rd#?%"
    url = make_url(
        build_database_url(
            user="adm@in",
            password=password,
            host="db.example.internal",
            port=6543,
            database="aegis",
        )
    )
    assert url.username == "adm@in"
    assert url.password == password
    assert url.host == "db.example.internal"
    assert url.port == 6543
    assert url.database == "aegis"


def test_disable_means_no_connect_args() -> None:
    assert build_connect_args("disable") == {}
    assert build_ssl_context("disable") is None


def test_require_encrypts_without_checking_the_certificate() -> None:
    context = build_ssl_context("require")
    assert context is not None
    assert context.verify_mode == ssl.CERT_NONE
    assert context.check_hostname is False
    assert isinstance(build_connect_args("require")["ssl"], ssl.SSLContext)


def test_verify_full_checks_the_certificate_and_the_host() -> None:
    context = build_ssl_context("verify-full")
    assert context is not None
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True


def test_verify_full_reads_the_ca_file() -> None:
    with pytest.raises((FileNotFoundError, ssl.SSLError)):
        build_ssl_context("verify-full", "/no/such/ca.pem")


def _settings(**extra: object) -> Settings:
    return Settings.model_validate(
        {
            "app_env": "test",
            "debug": False,
            "log_level": "INFO",
            "log_format": "console",
            "cors_allowed_origins": [],
            "postgres_user": "aegis",
            "postgres_password": "pw",
            "postgres_db": "aegis",
            "postgres_host": "database",
            "postgres_port": 5432,
            "db_pool_size": 1,
            "db_max_overflow": 1,
            **extra,
        },
    )


def test_settings_default_to_no_tls() -> None:
    try:
        settings = _settings()
    except ValidationError:
        pytest.skip("the other required settings are not in the environment")
    assert settings.postgres_sslmode == "disable"
    assert settings.database_connect_args == {}


def test_settings_reject_an_unknown_sslmode() -> None:
    with pytest.raises(ValidationError):
        _settings(postgres_sslmode="prefer")
