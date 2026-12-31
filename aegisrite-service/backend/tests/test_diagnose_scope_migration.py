"""Migration 0054 (Aegis v2, B3): the solution record gains `scope` and `diagnose_timed_out`,
`db_activity` is added and the timeline accepts the three DIAGNOSE_* events; the downgrade takes
them all back and the upgrade can be run again.

It works on a scratch database made beside the test database (it needs TEST_DATABASE_URL, whose
user may create databases), so it never touches the shared one.
"""

import asyncio
from collections.abc import Iterator

import pytest
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from alembic import command
from app.core.config import settings
from tests.conftest import BACKEND_DIR, TEST_DATABASE_URL

SCRATCH = "aegis_b3_scope"
EVENTS = ("DIAGNOSE_STARTED", "DIAGNOSE_COMPLETED", "DIAGNOSE_TIMED_OUT")


@pytest.fixture
def scratch_url(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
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
    monkeypatch.setattr(settings, "database_url_override", url)  # env.py reads the settings
    try:
        yield url
    finally:
        asyncio.run(recreate(create=False))


async def shape(url: str) -> dict[str, object]:
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            columns = set(
                (
                    await conn.execute(
                        text(
                            "SELECT column_name FROM information_schema.columns "
                            "WHERE table_name = 'incident_solutions'"
                        )
                    )
                ).scalars()
            )
            table = await conn.scalar(text("SELECT to_regclass('public.db_activity')"))
            check = await conn.scalar(
                text(
                    "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conname = 'ck_incident_events_type'"
                )
            )
    finally:
        await engine.dispose()
    return {
        "scope": "scope" in columns,
        "timed_out": "diagnose_timed_out" in columns,
        "table": table is not None,
        "events": [event in str(check) for event in EVENTS],
        "old_event_kept": "MANUAL_TAKEN" in str(check),
    }


def test_0054_upgrades_downgrades_and_upgrades_again(scratch_url: str) -> None:
    config = Config(str(BACKEND_DIR / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    new = {
        "scope": True,
        "timed_out": True,
        "table": True,
        "events": [True, True, True],
        "old_event_kept": True,
    }
    old = {
        "scope": False,
        "timed_out": False,
        "table": False,
        "events": [False, False, False],
        "old_event_kept": True,
    }
    command.upgrade(config, "head")
    assert asyncio.run(shape(scratch_url)) == new
    # Back to the revision before 0054 (0055, B4, sits on top of it; it is downgraded first).
    command.downgrade(config, "0053_agent_step_rationale")
    assert asyncio.run(shape(scratch_url)) == old
    command.upgrade(config, "head")
    assert asyncio.run(shape(scratch_url)) == new
