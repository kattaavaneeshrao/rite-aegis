"""Migrations 0060 and 0061 (SDLC v5): `sdlc_qa` becomes `sdlc_pre_qa` in place (its model link and
pause stay), `sdlc_post_qa` is added, the work item gets the v5 statuses and the timeline the new
entries; the downgrade reverses all of it.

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

BEFORE = "0059_sdlc_integration"
AFTER = "0061_sdlc_v5_events"
SCRATCH = "aegis_v5_sdlc_agents"
MODEL = "6c2e8a1f-3d54-4fab-9e71-4b8d0f2a5c33"
STATUS_CHECK = (
    "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
    "WHERE conname = 'ck_sdlc_work_items_status'"
)
TYPE_CHECK = (
    "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'ck_incident_events_type'"
)
STATUS_WIDTH = (
    "SELECT character_maximum_length FROM information_schema.columns "
    "WHERE table_name = 'sdlc_work_items' AND column_name = 'status'"
)
NEW_STATUSES = (
    "PRE_QA",
    "ENVIRONMENT_ISSUE",
    "NOT_REPRODUCIBLE",
    "DEPLOYING",
    "POST_QA",
    "RESOLVED",
)
NEW_ENTRIES = (
    "CODE_FIX_ENVIRONMENT_ISSUE",
    "CODE_FIX_DEPLOYED",
    "CODE_FIX_POST_QA_FAILED",
    "CODE_FIX_RESOLVED",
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


def _one(engine: AsyncEngine, statement: str) -> Any:
    return asyncio.run(_scalars(engine, statement))[0]


async def _seed_qa(engine: AsyncEngine) -> None:
    """A model linked to the old QA agent, and the agent paused."""
    await _exec(
        engine,
        "INSERT INTO ai_models (id, name, kind, base_url, model, timeout_seconds, "
        "answer_timeout_seconds, max_input_chars, structured_output, revision, last_test, "
        f"updated_by, updated_at) VALUES ('{MODEL}', 'Qwen', 'vLLM', 'https://q.example.com/v1', "
        "'qwen3.6', 20, 40, 24000, 'json_schema', 1, '{}'::jsonb, 'tests', now())",
    )
    await _exec(engine, f"UPDATE agents SET ai_model_id = '{MODEL}' WHERE key = 'sdlc_qa'")
    await _exec(
        engine,
        "INSERT INTO agent_controls (id, agent_id, product_id, environment_id, paused, "
        "forced_shadow, allow_list, limits, updated_by) "
        "SELECT gen_random_uuid(), a.id, NULL, NULL, true, false, '{}', '{}'::jsonb, 'tests' "
        "FROM agents a WHERE a.key = 'sdlc_qa'",
    )


async def _seed_post_qa(engine: AsyncEngine) -> None:
    """What Aegis can hold for the new agent by now: a pause, a run and a step."""
    await _exec(
        engine,
        "INSERT INTO agent_controls (id, agent_id, product_id, environment_id, paused, "
        "forced_shadow, allow_list, limits, updated_by) "
        "SELECT gen_random_uuid(), a.id, NULL, NULL, true, false, '{}', '{}'::jsonb, 'tests' "
        "FROM agents a WHERE a.key = 'sdlc_post_qa'",
    )
    await _exec(
        engine,
        "INSERT INTO agent_runs (id, agent_id, capability, product, environment, workflow_id, "
        "trigger, status, started_at, ended_at) SELECT gen_random_uuid(), a.id, 'code_fix', "
        "'RITESYNC', 'LOCAL_STACK', 'w-1', 'approval', 'completed', now(), now() "
        "FROM agents a WHERE a.key = 'sdlc_post_qa'",
    )
    await _exec(
        engine,
        "INSERT INTO agent_steps (id, run_id, seq, step_type, latency_ms) "
        "SELECT gen_random_uuid(), id, 1, 'check', 5 FROM agent_runs",
    )


def test_qa_is_renamed_post_qa_is_added_and_both_are_reversed(scratch_database: str) -> None:
    config = _alembic()
    command.upgrade(config, BEFORE)

    engine = create_async_engine(scratch_database, poolclass=NullPool)
    try:
        asyncio.run(_seed_qa(engine))
        assert _one(engine, STATUS_WIDTH) == 16
        assert "POST_QA" not in _one(engine, STATUS_CHECK)

        command.upgrade(config, AFTER)
        keys = set(asyncio.run(_scalars(engine, "SELECT key FROM agents WHERE key LIKE 'sdlc_%'")))
        assert keys == {
            "sdlc_planner",
            "sdlc_pre_qa",
            "sdlc_coder",
            "sdlc_reviewer",
            "sdlc_post_qa",
        }
        cards = asyncio.run(
            _scalars(
                engine,
                "SELECT key || '|' || name || '|' || identity || '|' || kind || '|' || "
                "autonomy_max || '|' || deployed::text FROM agents "
                "WHERE key IN ('sdlc_pre_qa', 'sdlc_post_qa') ORDER BY key",
            )
        )
        assert cards == [
            "sdlc_post_qa|SDLC Post QA|aegis-sdlc-post-qa|internal|L1|false",
            "sdlc_pre_qa|SDLC Pre QA|aegis-sdlc-pre-qa|internal|L1|false",
        ]
        # The renamed agent keeps its model link and its pause; the new one has a filled card.
        assert (
            _one(engine, "SELECT ai_model_id::text FROM agents WHERE key = 'sdlc_pre_qa'") == MODEL
        )
        assert _one(engine, "SELECT count(*) FROM agent_controls") == 1
        assert (
            _one(
                engine,
                "SELECT count(*) FROM agents WHERE key = 'sdlc_post_qa' AND description <> '' "
                "AND triggered_by <> '' AND jsonb_array_length(tools) > 0 "
                "AND jsonb_array_length(guardrails) > 0",
            )
            == 1
        )
        # The work item takes the new statuses and the timeline the new entries.
        assert _one(engine, STATUS_WIDTH) == 24
        status_check = _one(engine, STATUS_CHECK)
        for status in NEW_STATUSES:
            assert f"'{status}'" in status_check
        type_check = _one(engine, TYPE_CHECK)
        for entry in (*NEW_ENTRIES, "CODE_FIX_MERGED"):
            assert f"'{entry}'" in type_check

        asyncio.run(_seed_post_qa(engine))
        assert _one(engine, "SELECT count(*) FROM agent_controls") == 2

        command.downgrade(config, BEFORE)
        assert set(
            asyncio.run(_scalars(engine, "SELECT key FROM agents WHERE key LIKE 'sdlc_%'"))
        ) == {"sdlc_planner", "sdlc_qa", "sdlc_coder", "sdlc_reviewer"}
        assert (
            _one(engine, "SELECT name || '|' || identity FROM agents WHERE key = 'sdlc_qa'")
            == "SDLC QA|aegis-sdlc-qa"
        )
        assert _one(engine, "SELECT ai_model_id::text FROM agents WHERE key = 'sdlc_qa'") == MODEL
        for table in ("agent_runs", "agent_steps"):
            assert _one(engine, f"SELECT count(*) FROM {table}") == 0
        assert _one(engine, "SELECT count(*) FROM agent_controls") == 1
        assert _one(engine, STATUS_WIDTH) == 16
        assert "POST_QA" not in _one(engine, STATUS_CHECK)
        assert "CODE_FIX_RESOLVED" not in _one(engine, TYPE_CHECK)

        command.upgrade(config, "head")
        assert "sdlc_post_qa" in set(asyncio.run(_scalars(engine, "SELECT key FROM agents")))
    finally:
        asyncio.run(engine.dispose())
