"""Migration 0058 (SDLC integration, S2): the four SDLC agents are registered, `ai_models` gets
`fit_for_coding`, and the downgrade removes both with what refers to the agents.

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

BEFORE = "0057_oversight_audit"
AFTER = "0058_sdlc_agents"  # this test is 0058's; 0060 renames sdlc_qa (its own test)
SCRATCH = "aegis_s2_sdlc_agents"
SDLC_KEYS = ["sdlc_coder", "sdlc_planner", "sdlc_qa", "sdlc_reviewer"]
MODEL = "5b1d7f0e-2c43-4e9a-8d60-3a7c9e1f4b22"
HAS_COLUMN = (
    "SELECT count(*) FROM information_schema.columns "
    "WHERE table_name = 'ai_models' AND column_name = 'fit_for_coding'"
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


async def _seed_before(engine: AsyncEngine) -> None:
    """A model (before the flag existed) linked to Detect, and Detect paused."""
    await _exec(
        engine,
        "INSERT INTO ai_models (id, name, kind, base_url, model, timeout_seconds, "
        "answer_timeout_seconds, max_input_chars, structured_output, revision, last_test, "
        f"updated_by, updated_at) VALUES ('{MODEL}', 'Qwen', 'vLLM', 'https://q.example.com/v1', "
        "'qwen3.6', 20, 40, 24000, 'json_schema', 1, '{}'::jsonb, 'tests', now())",
    )
    await _exec(engine, f"UPDATE agents SET ai_model_id = '{MODEL}' WHERE key = 'detect'")
    await _exec(
        engine,
        "INSERT INTO agent_controls (id, agent_id, product_id, environment_id, paused, "
        "forced_shadow, allow_list, limits, updated_by) "
        "SELECT gen_random_uuid(), a.id, NULL, NULL, true, false, '{}', '{}'::jsonb, 'tests' "
        "FROM agents a WHERE a.key = 'detect'",
    )


async def _seed_sdlc(engine: AsyncEngine) -> None:
    """What Aegis can hold for the SDLC agents by now: a model link, a pause, a run and a step."""
    await _exec(
        engine,
        f"UPDATE ai_models SET fit_for_coding = true WHERE id = '{MODEL}'",
    )
    await _exec(engine, f"UPDATE agents SET ai_model_id = '{MODEL}' WHERE key = 'sdlc_coder'")
    await _exec(
        engine,
        "INSERT INTO agent_controls (id, agent_id, product_id, environment_id, paused, "
        "forced_shadow, allow_list, limits, updated_by) "
        "SELECT gen_random_uuid(), a.id, NULL, NULL, true, false, '{}', '{}'::jsonb, 'tests' "
        "FROM agents a WHERE a.key = 'sdlc_coder'",
    )
    await _exec(
        engine,
        "INSERT INTO agent_runs (id, agent_id, capability, product, environment, workflow_id, "
        "trigger, status, started_at, ended_at) SELECT gen_random_uuid(), a.id, 'code_fix', "
        "'RITESYNC', 'LOCAL_STACK', 'w-1', 'approval', 'completed', now(), now() "
        "FROM agents a WHERE a.key = 'sdlc_coder'",
    )
    await _exec(
        engine,
        "INSERT INTO agent_steps (id, run_id, seq, step_type, latency_ms) "
        "SELECT gen_random_uuid(), id, 1, 'edit', 5 FROM agent_runs",
    )


def test_the_agents_and_the_flag_are_added_and_removed(scratch_database: str) -> None:
    config = _alembic()
    command.upgrade(config, BEFORE)

    engine = create_async_engine(scratch_database, poolclass=NullPool)
    try:
        asyncio.run(_seed_before(engine))
        before_keys = set(asyncio.run(_scalars(engine, "SELECT key FROM agents")))
        assert not before_keys & set(SDLC_KEYS)
        assert asyncio.run(_scalars(engine, HAS_COLUMN)) == [0]

        command.upgrade(config, AFTER)
        assert asyncio.run(_scalars(engine, HAS_COLUMN)) == [1]
        keys = set(asyncio.run(_scalars(engine, "SELECT key FROM agents")))
        assert keys == before_keys | set(SDLC_KEYS)
        cards = asyncio.run(
            _scalars(
                engine,
                "SELECT key || '|' || name || '|' || identity || '|' || kind || '|' || "
                "autonomy_max || '|' || deployed::text FROM agents WHERE key LIKE 'sdlc_%' "
                "ORDER BY key",
            )
        )
        assert cards == [
            "sdlc_coder|SDLC Coder|aegis-sdlc-coder|internal|L1|false",
            "sdlc_planner|SDLC Planner|aegis-sdlc-planner|internal|L1|false",
            "sdlc_qa|SDLC QA|aegis-sdlc-qa|internal|L1|false",
            "sdlc_reviewer|SDLC Reviewer|aegis-sdlc-reviewer|internal|L1|false",
        ]
        # Cards are filled in; the existing model is not fit for coding until an Admin says so;
        # Detect's link and pause are untouched.
        assert asyncio.run(
            _scalars(
                engine,
                "SELECT count(*) FROM agents WHERE key LIKE 'sdlc_%' AND description <> '' "
                "AND triggered_by <> '' AND jsonb_array_length(tools) > 0 "
                "AND jsonb_array_length(guardrails) > 0",
            )
        ) == [4]
        assert asyncio.run(_scalars(engine, "SELECT fit_for_coding FROM ai_models")) == [False]
        assert asyncio.run(
            _scalars(engine, "SELECT ai_model_id::text FROM agents WHERE key = 'detect'")
        ) == [MODEL]
        assert asyncio.run(_scalars(engine, "SELECT count(*) FROM agent_controls")) == [1]

        asyncio.run(_seed_sdlc(engine))
        assert asyncio.run(_scalars(engine, "SELECT count(*) FROM agent_controls")) == [2]

        command.downgrade(config, BEFORE)
        assert asyncio.run(_scalars(engine, HAS_COLUMN)) == [0]
        assert set(asyncio.run(_scalars(engine, "SELECT key FROM agents"))) == before_keys
        # The SDLC agents' pauses, runs and steps went with them; everything else stayed.
        for table in ("agent_runs", "agent_steps"):
            assert asyncio.run(_scalars(engine, f"SELECT count(*) FROM {table}")) == [0]
        assert asyncio.run(_scalars(engine, "SELECT count(*) FROM agent_controls")) == [1]
        assert asyncio.run(_scalars(engine, "SELECT name FROM ai_models")) == ["Qwen"]
        assert asyncio.run(
            _scalars(engine, "SELECT ai_model_id::text FROM agents WHERE key = 'detect'")
        ) == [MODEL]

        command.upgrade(config, AFTER)
        assert set(asyncio.run(_scalars(engine, "SELECT key FROM agents"))) == before_keys | set(
            SDLC_KEYS
        )
        assert asyncio.run(_scalars(engine, "SELECT fit_for_coding FROM ai_models")) == [False]
    finally:
        asyncio.run(engine.dispose())
