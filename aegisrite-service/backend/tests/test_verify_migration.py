"""Migration 0056 (Aegis v2, B6): `VERIFYING`, Verify's timeline entries, `incident_verifications`,
`fix_records` and the deployed Verify agent; the downgrade takes them back (an incident being
verified goes back to OPEN, the new timeline entries and delivery records are removed) and the
upgrade can be run again.

It works on a scratch database made beside the test database (it needs TEST_DATABASE_URL, whose
user may create databases and, for the rows it plants, switch off foreign-key checks), so it
never touches the shared one.
"""

import asyncio
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from alembic import command
from app.core.config import settings
from tests.conftest import BACKEND_DIR, TEST_DATABASE_URL

SCRATCH = "aegis_b6_verify"
NEW_EVENTS = (
    "VERIFY_STARTED",
    "VERIFY_PASSED",
    "VERIFY_FAILED",
    "VERIFY_RETRY",
    "VERIFY_GAVE_UP",
    "FIX_RECORD_DRAFTED",
    "FIX_RECORD_APPROVED",
    "FIX_RECORD_REJECTED",
)
INCIDENT = uuid.uuid4()
OTHER = uuid.uuid4()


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


async def shape(url: str) -> dict[str, Any]:
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            check = str(
                await conn.scalar(
                    text(
                        "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                        "WHERE conname = 'ck_incident_events_type'"
                    )
                )
            )
            states = str(
                await conn.scalar(
                    text(
                        "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                        "WHERE conname = 'ck_incidents_status'"
                    )
                )
            )
            deployed = await conn.scalar(text("SELECT deployed FROM agents WHERE key = 'verify'"))
            tables = [
                await conn.scalar(text(f"SELECT to_regclass('public.{name}')")) is not None
                for name in ("incident_verifications", "fix_records")
            ]
    finally:
        await engine.dispose()
    return {
        "verifying": "VERIFYING" in states,
        "events": [event in check for event in NEW_EVENTS],
        "old_event_kept": "RESOLVED" in check and "PLANNING_ROUNDS_EXHAUSTED" in check,
        "tables": tables,
        "agent_deployed": deployed,
    }


async def plant(url: str) -> None:
    """An incident being verified with its timeline, and a verify_failed and an opened delivery
    record. The foreign keys are switched off for the session: the rows are only for the
    downgrade to find."""
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("SET session_replication_role = replica"))
            await conn.execute(
                text(
                    "INSERT INTO incidents (id, incident_key, rule_id, product, environment, "
                    "priority, status, summary, diagnostic_pack, created_at, updated_at, "
                    "source_event_id, product_id, environment_id, entity, grouping_key, title, "
                    "tier, outcome, detection_count, first_seen_at, last_seen_at, workflow_id, "
                    "workflow_run_id) VALUES (:id, 'INC-1', 'F01', 'RITESYNC', 'LOCAL_STACK', "
                    "'HIGH', 'VERIFYING', 's', '{}', now(), now(), 'e1', :pid, :eid, 'T', 'g', "
                    "'t', 'approve', 'running', 1, now(), now(), 'w', 'r')"
                ),
                {"id": INCIDENT, "pid": uuid.uuid4(), "eid": uuid.uuid4()},
            )
            for seq, kind in enumerate(("DETECTED", "VERIFY_STARTED", "VERIFY_PASSED"), start=1):
                await conn.execute(
                    text(
                        "INSERT INTO incident_events (id, incident_id, seq, type, occurred_at, "
                        "actor, actor_type) VALUES (:id, :i, :seq, :type, now(), 'a', 'system')"
                    ),
                    {"id": uuid.uuid4(), "i": INCIDENT, "seq": seq, "type": kind},
                )
            for event, kind in (("e1", "verify_failed"), ("e2", "opened")):
                await conn.execute(
                    text(
                        "INSERT INTO notification_deliveries (id, event_id, incident_id, product, "
                        "environment, kind, channel, box_id, status, attempts, created_at) VALUES "
                        "(:id, :e, :i, 'RITESYNC', 'LOCAL_STACK', :kind, 'teams', 'b1', 'sent', "
                        "1, now())"
                    ),
                    {"id": uuid.uuid4(), "e": event, "i": INCIDENT, "kind": kind},
                )
    finally:
        await engine.dispose()


async def rows(url: str) -> dict[str, Any]:
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            return {
                "status": await conn.scalar(
                    text("SELECT status FROM incidents WHERE id = :i"), {"i": INCIDENT}
                ),
                "events": sorted(
                    (
                        await conn.execute(
                            text("SELECT type FROM incident_events WHERE incident_id = :i"),
                            {"i": INCIDENT},
                        )
                    ).scalars()
                ),
                "kinds": sorted(
                    (await conn.execute(text("SELECT kind FROM notification_deliveries"))).scalars()
                ),
            }
    finally:
        await engine.dispose()


def test_0056_upgrades_downgrades_with_data_and_upgrades_again(scratch_url: str) -> None:
    config = Config(str(BACKEND_DIR / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    new = {
        "verifying": True,
        "events": [True] * len(NEW_EVENTS),
        "old_event_kept": True,
        "tables": [True, True],
        "agent_deployed": True,
    }
    old = {
        "verifying": False,
        "events": [False] * len(NEW_EVENTS),
        "old_event_kept": True,
        "tables": [False, False],
        "agent_deployed": False,
    }
    command.upgrade(config, "head")
    assert asyncio.run(shape(scratch_url)) == new
    asyncio.run(plant(scratch_url))

    command.downgrade(config, "0055_planning_rounds")
    assert asyncio.run(shape(scratch_url)) == old
    # The incident being verified is open again; what 0055 did not know is gone, the rest stays.
    assert asyncio.run(rows(scratch_url)) == {
        "status": "OPEN",
        "events": ["DETECTED"],
        "kinds": ["opened"],
    }

    command.upgrade(config, "head")
    assert asyncio.run(shape(scratch_url)) == new
