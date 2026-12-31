"""The two migrations that were built in parallel on 0055 and are now chained: 0056 (Verify, B6)
then 0057 (Oversight and Audit, B7).

Neither migration rewrites a CHECK constraint the other one rewrites: 0056 widens
`incidents.status` and `incident_events.type`; 0057 only adds tables and loosens
`notification_deliveries.incident_id`. This test keeps it that way. It upgrades a scratch database
to head, plants rows that use both packages' new values, downgrades two steps (0057, then 0056),
checks that each step left exactly the other's work in place, and upgrades again.

It needs TEST_DATABASE_URL (a user that may create databases) and never touches the shared one.
"""

import asyncio
import uuid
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

SCRATCH = "aegis_b6b7_chain"
VERIFY_EVENTS = (
    "VERIFY_STARTED",
    "VERIFY_PASSED",
    "VERIFY_FAILED",
    "VERIFY_RETRY",
    "VERIFY_GAVE_UP",
    "FIX_RECORD_DRAFTED",
    "FIX_RECORD_APPROVED",
    "FIX_RECORD_REJECTED",
)
B7_TABLES = (
    "oversight_reviews",
    "oversight_queue",
    "oversight_cursors",
    "audit_reports",
    "audit_findings",
    "audit_report_items",
)
B6_TABLES = ("incident_verifications", "fix_records")
INCIDENT = uuid.uuid4()
DEFINITION = "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = '{name}'"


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


async def scalar(engine: AsyncEngine, statement: str) -> Any:
    async with engine.connect() as conn:
        return await conn.scalar(text(statement))


async def column(engine: AsyncEngine, statement: str) -> list[Any]:
    async with engine.connect() as conn:
        return sorted((await conn.execute(text(statement))).scalars())


async def shape(engine: AsyncEngine) -> dict[str, Any]:
    events = str(await scalar(engine, DEFINITION.format(name="ck_incident_events_type")))
    states = str(await scalar(engine, DEFINITION.format(name="ck_incidents_status")))
    present = {}
    for table in (*B6_TABLES, *B7_TABLES):
        present[table] = await scalar(engine, f"SELECT to_regclass('public.{table}') IS NOT NULL")
    return {
        "verifying": "VERIFYING" in states,
        "verify_events": all(name in events for name in VERIFY_EVENTS),
        "no_verify_events": not any(name in events for name in VERIFY_EVENTS),
        # What 0055 and earlier allowed stays in force whichever package is applied.
        "older_values": "PLANNING_ROUNDS_EXHAUSTED" in events
        and "AWAITING_CODE_FIX" in states
        and "RESOLVED" in events,
        "b6_tables": [present[t] for t in B6_TABLES],
        "b7_tables": [present[t] for t in B7_TABLES],
        "delivery_incident_nullable": await scalar(
            engine,
            "SELECT is_nullable = 'YES' FROM information_schema.columns "
            "WHERE table_name = 'notification_deliveries' AND column_name = 'incident_id'",
        ),
        "verify_deployed": await scalar(engine, "SELECT deployed FROM agents WHERE key = 'verify'"),
        "oversight_deployed": await scalar(
            engine, "SELECT deployed FROM agents WHERE key = 'oversight'"
        ),
    }


async def plant(engine: AsyncEngine) -> None:
    """An incident being verified, with both packages' new values around it. The foreign keys are
    switched off for the session: the rows are only for the downgrades to find."""
    verification = uuid.uuid4()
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
        for seq, kind in enumerate(("DETECTED", *VERIFY_EVENTS), start=1):
            await conn.execute(
                text(
                    "INSERT INTO incident_events (id, incident_id, seq, type, occurred_at, "
                    "actor, actor_type) VALUES (:id, :i, :seq, :type, now(), 'a', 'system')"
                ),
                {"id": uuid.uuid4(), "i": INCIDENT, "seq": seq, "type": kind},
            )
        deliveries = (
            ("e1", "opened", INCIDENT),
            ("e2", "verify_failed", INCIDENT),
            ("e3", "fix_record_pending", INCIDENT),
            ("e4", "oversight_serious", INCIDENT),
            ("e5", "oversight_serious", None),
        )
        for event, kind, incident in deliveries:
            await conn.execute(
                text(
                    "INSERT INTO notification_deliveries (id, event_id, incident_id, product, "
                    "environment, kind, channel, box_id, status, attempts, created_at) VALUES "
                    "(:id, :e, :i, 'RITESYNC', 'LOCAL_STACK', :kind, 'teams', 'b1', 'sent', "
                    "1, now())"
                ),
                {"id": uuid.uuid4(), "e": event, "i": incident, "kind": kind},
            )
        await conn.execute(
            text(
                "INSERT INTO incident_verifications (id, incident_id, attempt, state, "
                "window_seconds, started_at, ends_at, finished_at, start_seq, next, created_at, "
                "updated_at) VALUES (:id, :i, 1, 'failed', 60, now(), now(), now(), 2, "
                "'retry_diagnose', now(), now())"
            ),
            {"id": verification, "i": INCIDENT},
        )
        await conn.execute(
            text(
                "INSERT INTO fix_records (id, incident_id, verification_id, incident_ref, "
                "product, environment, title, root_cause, resolution, resolution_type, "
                "verification_outcome, drafted_by, drafted_at, status, decided_by, decided_at, "
                "created_at, updated_at) VALUES (:id, :i, :v, 'INC-1', 'RITESYNC', "
                "'LOCAL_STACK', 't', 'c', 'r', 'action', 'verified', 'verify', now(), "
                "'approved', 'lead@rite.digital', now(), now(), now())"
            ),
            {"id": uuid.uuid4(), "i": INCIDENT, "v": verification},
        )
        # Oversight's records about Verify's decisions (the new `verify` kind and agent).
        await conn.execute(
            text(
                "INSERT INTO oversight_reviews (id, reviewed_at, product, environment, "
                "incident_id, agent, decision_kind, decision_table, decision_id, "
                "decision_summary, verdict, reason, checks) VALUES (:id, now(), 'RITESYNC', "
                "'LOCAL_STACK', :i, 'verify', 'verify', 'incident_verifications', :d, 's', "
                "'serious', 'r', '[]'::jsonb)"
            ),
            {"id": uuid.uuid4(), "i": INCIDENT, "d": str(verification)},
        )
        await conn.execute(
            text(
                "INSERT INTO oversight_queue (decision_table, decision_id, product, "
                "environment, incident_id, agent, decision_kind, decided_at, enqueued_at, "
                "detail) VALUES ('fix_records', 'x', 'RITESYNC', 'LOCAL_STACK', :i, 'person', "
                "'other', now(), now(), '{}'::jsonb)"
            ),
            {"i": INCIDENT},
        )


async def rows(engine: AsyncEngine) -> dict[str, Any]:
    return {
        "status": await scalar(engine, f"SELECT status FROM incidents WHERE id = '{INCIDENT}'"),
        "events": await column(
            engine, f"SELECT type FROM incident_events WHERE incident_id = '{INCIDENT}'"
        ),
        "kinds": await column(engine, "SELECT kind FROM notification_deliveries"),
    }


def test_0056_then_0057_downgrade_two_steps_with_both_packages_data(scratch_url: str) -> None:
    config = Config(str(BACKEND_DIR / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    engine = create_async_engine(scratch_url, poolclass=NullPool)
    try:
        command.upgrade(config, "head")
        both = asyncio.run(shape(engine))
        assert both == {
            "verifying": True,
            "verify_events": True,
            "no_verify_events": False,
            "older_values": True,
            "b6_tables": [True, True],
            "b7_tables": [True] * len(B7_TABLES),
            "delivery_incident_nullable": True,
            "verify_deployed": True,
            "oversight_deployed": True,
        }
        asyncio.run(plant(engine))

        # Step zero, everything after 0057 off: 0057 and 0056 are both still in place.
        command.downgrade(config, "0057_oversight_audit")
        assert asyncio.run(shape(engine)) == both

        # Step one, 0057 off: Verify's work is untouched (the VERIFYING incident, its events,
        # its tables and its deliveries stay), Oversight's is gone, and a delivery without an
        # incident or about Oversight is removed.
        command.downgrade(config, "-1")
        assert asyncio.run(shape(engine)) == both | {
            "b7_tables": [False] * len(B7_TABLES),
            "delivery_incident_nullable": False,
            "oversight_deployed": False,
        }
        assert asyncio.run(rows(engine)) == {
            "status": "VERIFYING",
            "events": sorted(("DETECTED", *VERIFY_EVENTS)),
            "kinds": ["fix_record_pending", "opened", "verify_failed"],
        }

        # Step two, 0056 off: back to what 0055 allowed.
        command.downgrade(config, "-1")
        assert asyncio.run(shape(engine)) == {
            "verifying": False,
            "verify_events": False,
            "no_verify_events": True,
            "older_values": True,
            "b6_tables": [False, False],
            "b7_tables": [False] * len(B7_TABLES),
            "delivery_incident_nullable": False,
            "verify_deployed": False,
            "oversight_deployed": False,
        }
        assert asyncio.run(rows(engine)) == {
            "status": "OPEN",
            "events": ["DETECTED"],
            "kinds": ["opened"],
        }

        command.upgrade(config, "head")
        assert asyncio.run(shape(engine)) == both
    finally:
        asyncio.run(engine.dispose())
