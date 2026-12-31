"""Migration 0052 (Aegis v2, B1b): the Audit agent is added, the hourly chain check's pauses move
to it from Oversight, Oversight becomes planned; and the downgrade hands everything back.

It works on a scratch database made beside the test database (it needs TEST_DATABASE_URL, whose
user may create databases), so it never touches the shared one.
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

BEFORE = "0051_agent_rename"
SCRATCH = "aegis_b1b_audit"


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
    # Alembic's env.py reads the database from the settings.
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


async def _seed(engine: AsyncEngine) -> None:
    """A product with one environment; oversight paused globally and in the environment."""
    await _exec(
        engine,
        "INSERT INTO products (id, key, name) VALUES (gen_random_uuid(), 'RITESYNC', 'RiteSync')",
    )
    await _exec(
        engine,
        "INSERT INTO environments (id, product_id, key, display_order, mode) "
        "SELECT gen_random_uuid(), id, 'LOCAL_STACK', 1, 'shadow' FROM products",
    )
    await _exec(
        engine,
        "INSERT INTO agent_controls (id, agent_id, product_id, environment_id, paused, "
        "forced_shadow, allow_list, limits, updated_by) "
        "SELECT gen_random_uuid(), a.id, NULL, NULL, true, false, '{}', '{}'::jsonb, 'tests' "
        "FROM agents a WHERE a.key = 'oversight'",
    )
    await _exec(
        engine,
        "INSERT INTO agent_controls (id, agent_id, product_id, environment_id, paused, "
        "forced_shadow, allow_list, limits, updated_by) "
        "SELECT gen_random_uuid(), a.id, e.product_id, e.id, true, false, '{}', '{}'::jsonb, "
        "'tests' FROM agents a, environments e WHERE a.key = 'oversight'",
    )


CONTROLS = (
    "SELECT a.key || ':' || (c.environment_id IS NULL)::text FROM agent_controls c "
    "JOIN agents a ON a.id = c.agent_id ORDER BY 1"
)
CARD = "SELECT deployed::text || ':' || description FROM agents WHERE key = '{key}'"


def test_audit_is_added_and_the_chain_checks_pauses_move_to_it(scratch_database: str) -> None:
    config = _alembic()
    command.upgrade(config, BEFORE)

    engine = create_async_engine(scratch_database, poolclass=NullPool)
    try:
        asyncio.run(_seed(engine))
        before_keys = set(asyncio.run(_scalars(engine, "SELECT key FROM agents")))
        assert "audit" not in before_keys
        old_card = asyncio.run(_scalars(engine, CARD.format(key="oversight")))[0]
        assert old_card.startswith("true:Verifies the audit ledger's hash chain every hour")
        assert asyncio.run(_scalars(engine, CONTROLS)) == [
            "oversight:false",
            "oversight:true",
        ]

        command.upgrade(config, "head")
        assert set(asyncio.run(_scalars(engine, "SELECT key FROM agents"))) == before_keys | {
            "audit",
            "sdlc_planner",
            "sdlc_pre_qa",
            "sdlc_coder",
            "sdlc_reviewer",
            "sdlc_post_qa",
        }
        audit = asyncio.run(
            _scalars(
                engine,
                "SELECT name || '|' || identity || '|' || deployed::text || '|' || kind "
                "FROM agents WHERE key = 'audit'",
            )
        )
        assert audit == ["Audit agent|aegis-audit|true|internal"]
        assert "hash chain" in asyncio.run(_scalars(engine, CARD.format(key="audit")))[0]
        # Oversight watches every decision (live from B7): deployed, with its new card.
        oversight = asyncio.run(_scalars(engine, CARD.format(key="oversight")))[0]
        assert oversight.startswith("true:Watches every decision as it happens")
        # The pauses went with the hourly check.
        assert asyncio.run(_scalars(engine, CONTROLS)) == ["audit:false", "audit:true"]

        # Downgrade: a scope oversight has again wins; the other pauses go back to it.
        asyncio.run(
            _exec(
                engine,
                "INSERT INTO agent_controls (id, agent_id, product_id, environment_id, paused, "
                "forced_shadow, allow_list, limits, updated_by) "
                "SELECT gen_random_uuid(), a.id, NULL, NULL, false, false, '{}', '{}'::jsonb, "
                "'tests' FROM agents a WHERE a.key = 'oversight'",
            )
        )
        command.downgrade(config, BEFORE)
        assert set(asyncio.run(_scalars(engine, "SELECT key FROM agents"))) == before_keys
        assert asyncio.run(_scalars(engine, CONTROLS)) == ["oversight:false", "oversight:true"]
        assert asyncio.run(
            _scalars(engine, "SELECT paused::text FROM agent_controls WHERE environment_id IS NULL")
        ) == ["false"]
        assert asyncio.run(_scalars(engine, CARD.format(key="oversight")))[0].startswith(
            "true:Verifies the audit ledger's hash chain every hour"
        )

        command.upgrade(config, "head")
        assert "audit" in set(asyncio.run(_scalars(engine, "SELECT key FROM agents")))
    finally:
        asyncio.run(engine.dispose())
