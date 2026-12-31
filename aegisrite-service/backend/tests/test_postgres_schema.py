"""POSTGRES_SCHEMA: Aegis's tables in their own schema, so environments can share one database."""

import asyncio

import pytest
from alembic.config import Config
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from alembic import command
from app.core.config import settings
from app.core.db_url import build_connect_args, check_schema_name
from tests.conftest import BACKEND_DIR
from tests.test_db_url import _settings

SCHEMA = "aegis_schema_test"


def test_the_schema_becomes_the_search_path() -> None:
    assert build_connect_args("disable", schema="aegis_dev") == {
        "server_settings": {"search_path": "aegis_dev"}
    }


def test_no_schema_leaves_the_connection_alone() -> None:
    assert build_connect_args("disable", schema=None) == {}
    assert build_connect_args("disable", schema="") == {}


def test_tls_and_schema_together() -> None:
    args = build_connect_args("require", schema="aegis_sit")
    assert set(args) == {"ssl", "server_settings"}


@pytest.mark.parametrize(
    "name",
    ["Aegis", "aegis-dev", "aegis dev", "1aegis", "pg_aegis", "a;drop schema public", "a" * 64, ""],
)
def test_unsafe_schema_names_are_refused(name: str) -> None:
    with pytest.raises(ValueError):
        check_schema_name(name)


@pytest.mark.parametrize("name", ["aegis_dev", "_aegis", "a" * 63, "aegis2"])
def test_plain_schema_names_are_accepted(name: str) -> None:
    assert check_schema_name(name) == name


def test_settings_check_the_schema_name() -> None:
    try:
        assert _settings(postgres_schema="aegis_dev").postgres_schema == "aegis_dev"
    except ValidationError:
        pytest.skip("the other required settings are not in the environment")
    with pytest.raises(ValidationError):
        _settings(postgres_schema="Aegis-Dev")


def test_an_empty_schema_setting_means_none() -> None:
    try:
        settings_ = _settings(postgres_schema="")
    except ValidationError:
        pytest.skip("the other required settings are not in the environment")
    assert settings_.postgres_schema is None
    assert "server_settings" not in settings_.database_connect_args


async def _query(url: str, schema: str | None, sql: str) -> list[tuple[object, ...]]:
    engine = create_async_engine(
        url, poolclass=NullPool, connect_args=build_connect_args("disable", schema=schema)
    )
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(sql))
            # DDL such as DROP SCHEMA returns no rows
            return [tuple(row) for row in result.all()] if result.returns_rows else []
    finally:
        await engine.dispose()


def test_migrations_build_a_second_copy_in_its_own_schema(
    migrated_database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every migration runs inside the schema: a second environment in the same database gets
    its own tables, version table and sequences, and the default schema is left as it was."""
    url = migrated_database_url
    asyncio.run(_query(url, None, f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE"))
    before = asyncio.run(
        _query(
            url,
            None,
            "SELECT count(*) FROM information_schema.tables WHERE table_schema = current_schema()",
        )
    )
    monkeypatch.setattr(settings, "postgres_schema", SCHEMA)
    config = Config(str(BACKEND_DIR / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    try:
        command.upgrade(config, "head")
        tables = {
            row[0]
            for row in asyncio.run(
                _query(
                    url,
                    None,
                    "SELECT table_name FROM information_schema.tables "
                    f"WHERE table_schema = '{SCHEMA}'",
                )
            )
        }
        assert {"alembic_version", "incidents", "audit_blocks", "people"} <= tables
        # A connection with the schema sees that copy; its ledger lock and sequence work there.
        assert asyncio.run(_query(url, SCHEMA, "SELECT current_schema()")) == [(SCHEMA,)]
        assert asyncio.run(_query(url, SCHEMA, "SELECT count(*) FROM incidents")) == [(0,)]
        asyncio.run(
            _query(
                url,
                SCHEMA,
                "SELECT pg_advisory_xact_lock(7352001, hashtext(current_schema())), "
                "nextval('incident_number_seq')",
            )
        )
        # The default schema's copy is untouched.
        after = asyncio.run(
            _query(
                url,
                None,
                "SELECT count(*) FROM information_schema.tables "
                "WHERE table_schema = current_schema()",
            )
        )
        assert after == before
    finally:
        asyncio.run(_query(url, None, f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE"))
