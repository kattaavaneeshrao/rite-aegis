"""Migration 0057 (Aegis v2, B7): the Oversight and Audit tables, the nullable delivery incident,
the cursors and the agent cards; the downgrade takes them back (with what these agents wrote) and
the upgrade can be run again.

It works on a scratch database made beside the test database (it needs TEST_DATABASE_URL, whose
user may create databases), so it never touches the shared one.
"""

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from alembic import command
from app.core.config import settings
from tests.conftest import BACKEND_DIR, TEST_DATABASE_URL

SCRATCH = "aegis_b7_oversight"
BEFORE = "0056_verify"
TABLES = (
    "oversight_reviews",
    "oversight_queue",
    "oversight_cursors",
    "audit_reports",
    "audit_findings",
    "audit_report_items",
)
SOURCES = {
    "detection_decisions",
    "incident_solutions",
    "action_decisions",
    "approvals",
    "solution_feedback",
    "incident_events",
    "incident_verifications",
    "fix_records",
}


def config() -> Config:
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    return cfg


def test_the_revision_chains_on_0056_and_is_the_only_head() -> None:
    script = ScriptDirectory.from_config(config())
    revision = script.get_revision("0057_oversight_audit")
    assert revision is not None and revision.down_revision == BEFORE
    r0058 = script.get_revision("0058_sdlc_agents")
    assert r0058 is not None and r0058.down_revision == "0057_oversight_audit"
    r0059 = script.get_revision("0059_sdlc_integration")
    assert r0059 is not None and r0059.down_revision == "0058_sdlc_agents"
    # later migrations chain on; the history stays one line with a single head
    assert len(script.get_heads()) == 1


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


async def query(engine: AsyncEngine, statement: str) -> list[Any]:
    async with engine.connect() as conn:
        return list((await conn.execute(text(statement))).scalars())


async def run(engine: AsyncEngine, statement: str) -> None:
    async with engine.begin() as conn:
        await conn.execute(text(statement))


async def present(engine: AsyncEngine) -> dict[str, bool]:
    found = {}
    for table in TABLES:
        found[table] = (await query(engine, f"SELECT to_regclass('public.{table}') IS NOT NULL"))[0]
    return found


CARD = "SELECT deployed::text || ':' || description FROM agents WHERE key = '{key}'"
INCIDENT_NULLABLE = (
    "SELECT is_nullable FROM information_schema.columns "
    "WHERE table_name = 'notification_deliveries' AND column_name = 'incident_id'"
)
DELIVERY = (
    "INSERT INTO notification_deliveries (id, event_id, incident_id, product, environment, "
    "kind, channel, box_id, status, attempts, created_at) VALUES (gen_random_uuid(), '{event}', "
    "{incident}, 'RITESYNC', 'LOCAL_STACK', '{kind}', 'teams', 'teams-1', 'sent', 1, now())"
)
RUN = (
    "INSERT INTO agent_runs (id, agent_id, capability, product, environment, workflow_id, "
    "trigger, status, outcome, started_at, ended_at) SELECT gen_random_uuid(), a.id, "
    "'{capability}', 'ALL', 'ALL', 'w-{capability}', 'schedule', 'completed', 'ok', now(), now() "
    "FROM agents a WHERE a.key = '{agent}'"
)


def test_0057_upgrades_downgrades_with_its_data_and_upgrades_again(scratch_url: str) -> None:
    cfg = config()
    command.upgrade(cfg, BEFORE)
    engine = create_async_engine(scratch_url, poolclass=NullPool)
    try:
        assert not any(asyncio.run(present(engine)).values())
        assert asyncio.run(query(engine, INCIDENT_NULLABLE)) == ["NO"]
        old_oversight = asyncio.run(query(engine, CARD.format(key="oversight")))[0]
        old_audit = asyncio.run(query(engine, CARD.format(key="audit")))[0]
        assert old_oversight.startswith("false:")
        asyncio.run(
            run(engine, DELIVERY.format(event="e-1", incident="gen_random_uuid()", kind="opened"))
        )

        command.upgrade(cfg, "head")
        assert all(asyncio.run(present(engine)).values())
        assert asyncio.run(query(engine, INCIDENT_NULLABLE)) == ["YES"]
        assert set(asyncio.run(query(engine, "SELECT source FROM oversight_cursors"))) == SOURCES
        # Only decisions made from now on are reviewed: the cursors start at the migration.
        assert asyncio.run(
            query(
                engine,
                "SELECT bool_and(cursor_at <= now() AND cursor_at > now() - interval '1 hour') "
                "FROM oversight_cursors",
            )
        ) == [True]
        oversight = asyncio.run(query(engine, CARD.format(key="oversight")))[0]
        audit = asyncio.run(query(engine, CARD.format(key="audit")))[0]
        assert oversight.startswith("true:Watches every decision as it happens")
        assert "Reviews on set intervals" in audit and "every week" in audit
        assert "hash chain" in audit

        # What this package's agents write, and a row of each kind that must survive.
        asyncio.run(
            run(engine, DELIVERY.format(event="e-2", incident="NULL", kind="oversight_serious"))
        )
        asyncio.run(
            run(
                engine,
                DELIVERY.format(
                    event="e-3", incident="gen_random_uuid()", kind="oversight_serious"
                ),
            )
        )
        asyncio.run(run(engine, RUN.format(capability="review_decision", agent="oversight")))
        asyncio.run(run(engine, RUN.format(capability="audit_review", agent="audit")))
        asyncio.run(run(engine, RUN.format(capability="chain_check", agent="audit")))
        asyncio.run(
            run(
                engine,
                "INSERT INTO agent_steps (id, run_id, seq, step_type, latency_ms) "
                "SELECT gen_random_uuid(), r.id, 1, 'review', 5 FROM agent_runs r "
                "WHERE r.capability = 'review_decision'",
            )
        )
        for detection in ("oversight_review", "audit_chain"):
            asyncio.run(
                run(
                    engine,
                    "INSERT INTO security_findings (id, product, environment, detection, subject, "
                    "severity, title, verdict, facts, status, escalated, occurrences, first_seen, "
                    "last_seen, created_at, updated_at) VALUES (gen_random_uuid(), 'RITESYNC', "
                    f"'LOCAL_STACK', '{detection}', 'review:x', 'high', 'A finding', 'Why', "
                    "'[]'::jsonb, 'open', false, 1, now(), now(), now(), now())",
                )
            )
        asyncio.run(
            run(
                engine,
                "INSERT INTO audit_reports (id, period_start, period_end, created_at, sample_size, "
                "findings_count, summary, status, trigger, stats) VALUES (gen_random_uuid(), "
                "now(), now(), now(), 0, 0, 'Nothing', 'complete', 'schedule', '{}'::jsonb)",
            )
        )

        command.downgrade(cfg, BEFORE)
        assert not any(asyncio.run(present(engine)).values())
        assert asyncio.run(query(engine, INCIDENT_NULLABLE)) == ["NO"]
        # The deliveries about Oversight (and any without an incident) are gone; the rest stay.
        assert asyncio.run(query(engine, "SELECT event_id FROM notification_deliveries")) == ["e-1"]
        assert asyncio.run(
            query(
                engine,
                "SELECT a.key || ':' || r.capability FROM agent_runs r JOIN agents a "
                "ON a.id = r.agent_id ORDER BY 1",
            )
        ) == ["audit:chain_check"]
        assert asyncio.run(query(engine, "SELECT count(*) FROM agent_steps")) == [0]
        assert asyncio.run(query(engine, "SELECT detection FROM security_findings")) == [
            "audit_chain"
        ]
        assert asyncio.run(query(engine, CARD.format(key="oversight")))[0] == old_oversight
        assert asyncio.run(query(engine, CARD.format(key="audit")))[0] == old_audit
        assert asyncio.run(
            query(engine, "SELECT last_heartbeat_at IS NULL FROM agents WHERE key = 'oversight'")
        ) == [True]

        command.upgrade(cfg, "head")
        assert all(asyncio.run(present(engine)).values())
        assert set(asyncio.run(query(engine, "SELECT source FROM oversight_cursors"))) == SOURCES
        assert asyncio.run(query(engine, INCIDENT_NULLABLE)) == ["YES"]
    finally:
        asyncio.run(engine.dispose())
