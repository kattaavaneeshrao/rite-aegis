"""Migration 0059 (SDLC integration, S5): the work item and event tables, their constraints and
indexes, and the downgrade that removes them with what was added to other tables.

It works on a scratch database made beside the test database (it needs TEST_DATABASE_URL), so it
never touches the shared one.
"""

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from alembic import command
from app.core.config import settings
from tests.conftest import BACKEND_DIR, TEST_DATABASE_URL

BEFORE = "0058_sdlc_agents"
SCRATCH = "aegis_s5_sdlc_integration"
TABLES = ("sdlc_work_items", "sdlc_events")
INDEXES = (
    "uq_sdlc_work_items_active_incident",
    "ix_sdlc_work_items_incident",
    "ix_sdlc_work_items_due",
    "ix_sdlc_events_item",
    "ix_sdlc_events_signal",
)
CHECKS = (
    "ck_sdlc_work_items_status",
    "ck_sdlc_work_items_round",
    "ck_sdlc_work_items_attempts",
    "ck_sdlc_events_outcome",
    "ck_sdlc_events_signal_state",
)
COLUMN = (
    "SELECT count(*) FROM information_schema.columns "
    "WHERE table_name = 'incident_verifications' AND column_name = 'work_item_id'"
)


@pytest.fixture
def scratch_database(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    if not TEST_DATABASE_URL:
        pytest.skip("Set TEST_DATABASE_URL to a disposable PostgreSQL database to run this test")
    url = make_url(TEST_DATABASE_URL).set(database=SCRATCH).render_as_string(hide_password=False)

    async def recreate(create: bool) -> None:
        admin = create_async_engine(
            TEST_DATABASE_URL, poolclass=NullPool, isolation_level="AUTOCOMMIT"
        )
        try:
            async with admin.connect() as conn:
                await conn.execute(text(f"DROP DATABASE IF EXISTS {SCRATCH} WITH (FORCE)"))
                if create:
                    await conn.execute(text(f"CREATE DATABASE {SCRATCH}"))
        finally:
            await admin.dispose()

    asyncio.run(recreate(create=True))
    monkeypatch.setattr(settings, "database_url_override", url)
    try:
        yield url
    finally:
        asyncio.run(recreate(create=False))


def _alembic() -> Config:
    config = Config(str(BACKEND_DIR / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    return config


async def _scalars(engine: AsyncEngine, statement: str) -> list[Any]:
    async with engine.connect() as conn:
        return list((await conn.execute(text(statement))).scalars())


async def _exec(engine: AsyncEngine, statement: str) -> None:
    async with engine.begin() as conn:
        await conn.execute(text(statement))


def q(engine: AsyncEngine, statement: str) -> list[Any]:
    return asyncio.run(_scalars(engine, statement))


def present(engine: AsyncEngine, kind: str, names: tuple[str, ...]) -> list[str]:
    listed = ", ".join(repr(n) for n in names)
    sql = {
        "table": f"SELECT table_name FROM information_schema.tables WHERE table_name IN ({listed})",
        "index": f"SELECT indexname FROM pg_indexes WHERE indexname IN ({listed})",
        "check": f"SELECT conname FROM pg_constraint WHERE conname IN ({listed})",
    }[kind]
    return sorted(q(engine, sql))


def test_the_tables_are_added_with_their_rules_and_removed_again(scratch_database: str) -> None:
    config = _alembic()
    command.upgrade(config, BEFORE)
    engine = create_async_engine(scratch_database, poolclass=NullPool)
    try:
        assert present(engine, "table", TABLES) == []
        assert q(engine, COLUMN) == [0]

        command.upgrade(config, "head")
        assert present(engine, "table", TABLES) == sorted(TABLES)
        assert present(engine, "index", INDEXES) == sorted(INDEXES)
        assert present(engine, "check", CHECKS) == sorted(CHECKS)
        assert q(engine, COLUMN) == [1]
        assert q(engine, "SELECT version_num FROM alembic_version")  # at head

        command.downgrade(config, BEFORE)
        assert present(engine, "table", TABLES) == []
        assert present(engine, "index", INDEXES) == []
        assert present(engine, "check", CHECKS) == []
        assert q(engine, COLUMN) == [0]

        command.upgrade(config, "head")
        assert present(engine, "table", TABLES) == sorted(TABLES)
        assert present(engine, "index", INDEXES) == sorted(INDEXES)
        assert q(engine, COLUMN) == [1]
    finally:
        asyncio.run(engine.dispose())
