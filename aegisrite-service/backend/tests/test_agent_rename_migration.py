"""Migration 0051 (Aegis v2, B1): a database that still has the old agent keys upgrades with its
controls, allow-lists, flags and decisions intact, and downgrades back.

It works on a scratch database made beside the test database (it needs TEST_DATABASE_URL, whose
user may create databases), so it never touches the shared one.
"""

import asyncio
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from alembic import command
from app.core.agent_keys import LEGACY_KEYS, canonical_agent_key
from app.core.config import settings
from app.repositories.audit_repo import AuditRepository
from app.schemas.audit import AuditActor
from tests.conftest import BACKEND_DIR, TEST_DATABASE_URL

BEFORE = "0050_notification_deliveries"
SCRATCH = "aegis_b1_rename"
OLD_KEYS = {"detection", "solution", "remediation", "ai", "oversight", "coding"}
NEW_KEYS = {
    "detect",
    "diagnose",
    "planning",
    "assistant",
    "verify",
    "oversight",
    "audit",
    "coding",
    "sdlc_planner",
    "sdlc_pre_qa",
    "sdlc_coder",
    "sdlc_reviewer",
    "sdlc_post_qa",
}
ALLOWED = ["A01", "A02"]


def test_legacy_keys_map_to_the_current_ones() -> None:
    assert LEGACY_KEYS == {
        "detection": "detect",
        "solution": "diagnose",
        "remediation": "planning",
        "ai": "assistant",
    }
    assert [canonical_agent_key(k) for k in ("remediation", "planning", "oversight", "x")] == [
        "planning",
        "planning",
        "oversight",
        "x",
    ]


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


async def _seed_old_state(engine: AsyncEngine) -> uuid.UUID:
    """A product with the remediation agent's control and a flag, and an incident with a decision
    recorded under the old key. Returns the incident's id."""
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO products (id, key, name) "
                "VALUES (gen_random_uuid(), 'RITESYNC', 'RiteSync')"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO environments (id, product_id, key, display_order, mode) "
                "SELECT gen_random_uuid(), id, 'LOCAL_STACK', 1, 'shadow' FROM products"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO agent_controls (id, agent_id, product_id, environment_id, paused, "
                "forced_shadow, allow_list, limits, updated_by) "
                "SELECT gen_random_uuid(), a.id, p.id, NULL, true, false, "
                "CAST(:allowed AS varchar(16)[]), '{}'::jsonb, 'system:tests' "
                "FROM agents a, products p WHERE a.key = 'remediation'"
            ).bindparams(allowed="{" + ",".join(ALLOWED) + "}")
        )
        await conn.execute(
            text(
                "INSERT INTO feature_flags (id, flag, product_id, environment_id, enabled, "
                "updated_by) SELECT gen_random_uuid(), 'remediation.execute', e.product_id, "
                "e.id, true, 'system:tests' FROM environments e"
            )
        )
        await conn.execute(
            text("UPDATE agents SET description = 'kept as is' WHERE key = 'detection'")
        )
    incident_id = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO incidents (id, incident_key, source_event_id, rule_id, product_id, "
                "environment_id, product, environment, entity, grouping_key, title, summary, "
                "priority, tier, status, outcome, diagnostic_pack, detection_count, "
                "first_seen_at, last_seen_at, workflow_id, workflow_run_id, created_at, "
                "updated_at) "
                "SELECT :id, 'k', 'e', 'F01', e.product_id, e.id, 'RITESYNC', e.key, 'E', 'g', "
                "'t', 's', 'LOW', 'approve', 'OPEN', 'pending', '{}'::jsonb, 1, now(), now(), 'w', "
                "'r', now(), now() FROM environments e"
            ).bindparams(id=incident_id)
        )
    async with factory() as session:
        await AuditRepository(session).append_block(
            "TEST_EVENT", {"n": 1}, actor=AuditActor.system("tests"), reason="A block"
        )
        await session.commit()
    await _decision(engine, incident_id, 1, "remediation")
    return incident_id


async def _decision(engine: AsyncEngine, incident_id: uuid.UUID, seq: int, key: str) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO action_decisions (incident_id, decision_seq, agent_key, entity, "
                "phase, outcome, check_no, reason, policy_version, evaluated_at, latency_ms) "
                "VALUES (:incident, :seq, :key, 'E', 'proposal', 'SHADOW', 0, 'r', 'v', now(), 1)"
            ).bindparams(incident=incident_id, seq=seq, key=key)
        )


async def _state(engine: AsyncEngine) -> dict[str, Any]:
    keys = set(await _scalars(engine, "SELECT key FROM agents"))
    controlled = await _scalars(
        engine,
        "SELECT a.key || ':' || c.paused || ':' || array_to_string(c.allow_list, ',') "
        "FROM agent_controls c JOIN agents a ON a.id = c.agent_id",
    )
    return {
        "keys": keys,
        "controls": controlled,
        "flags": await _scalars(engine, "SELECT flag FROM feature_flags"),
        "decisions": await _scalars(
            engine, "SELECT agent_key FROM action_decisions ORDER BY decision_seq"
        ),
        "audit_blocks": (await _scalars(engine, "SELECT count(*) FROM audit_blocks"))[0],
        "verify": await _scalars(
            engine, "SELECT deployed::text || ':' || name FROM agents WHERE key = 'verify'"
        ),
    }


def test_the_rename_upgrades_and_downgrades_with_its_data(scratch_database: str) -> None:
    config = _alembic()
    command.upgrade(config, BEFORE)

    engine = create_async_engine(scratch_database, poolclass=NullPool)
    try:
        incident_id = asyncio.run(_seed_old_state(engine))
        old = asyncio.run(_state(engine))
        assert old["keys"] == OLD_KEYS
        assert old["controls"] == ["remediation:true:A01,A02"]

        command.upgrade(config, "head")
        new = asyncio.run(_state(engine))
        assert new["keys"] == NEW_KEYS
        # The control, its pause and its allow-list follow the agent; so does the flag.
        # (0055, B4, then adds A08 to Planning's allow-list for RiteSync.)
        assert new["controls"] == ["planning:true:A01,A02,A08"]
        assert new["flags"] == ["planning.execute"]
        # (0056, B6, deploys it.)
        assert new["verify"] == ["true:Verify agent"]
        # History is not rewritten: the old decision keeps its key, read through the mapping.
        assert new["decisions"] == ["remediation"]
        assert canonical_agent_key(new["decisions"][0]) == "planning"
        assert new["audit_blocks"] == old["audit_blocks"] > 0

        # A decision recorded after the rename carries the new key; downgrading turns it back.
        asyncio.run(_decision(engine, incident_id, 2, "planning"))
        command.downgrade(config, BEFORE)
        back = asyncio.run(_state(engine))
        assert back["keys"] == OLD_KEYS
        assert back["controls"] == old["controls"]
        assert back["flags"] == ["remediation.execute"]
        assert back["decisions"] == ["remediation", "remediation"]
        assert back["verify"] == []
        assert back["audit_blocks"] == old["audit_blocks"]

        command.upgrade(config, "head")
        assert asyncio.run(_state(engine))["keys"] == NEW_KEYS
    finally:
        asyncio.run(engine.dispose())
