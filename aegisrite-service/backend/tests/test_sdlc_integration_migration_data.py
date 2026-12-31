"""Migration 0059 (SDLC integration, S5) with rows in the tables: at head the checks, NOT NULLs,
unique indexes and foreign keys refuse bad rows; the downgrade to 0058 removes both tables with data
in them (and the code-fix timeline entries and notices it added); the upgrade after it works.

It works on a scratch database made beside the test database (it needs TEST_DATABASE_URL, whose
user may create databases), as test_sdlc_agents_migration.py does, so the shared one is untouched.
"""

import asyncio
import json
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from alembic import command
from app.core.config import settings
from tests.conftest import BACKEND_DIR, TEST_DATABASE_URL

BEFORE = "0058_sdlc_agents"
SCRATCH = "aegis_s5_sdlc_integration_data"
PRODUCT = "11111111-1111-4111-8111-111111111111"
ENVIRONMENT = "22222222-2222-4222-8222-222222222222"
INCIDENT = "33333333-3333-4333-8333-333333333333"
OTHER_INCIDENT = "33333333-3333-4333-8333-444444444444"
CLOSED_INCIDENT = "33333333-3333-4333-8333-555555555555"
ITEM = "44444444-4444-4444-8444-444444444444"
APPROVAL = "55555555-5555-4555-8555-555555555555"
EVENT = "01K00000000000000000000001"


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


async def _exec(engine: AsyncEngine, statement: str, **params: Any) -> None:
    async with engine.begin() as conn:
        await conn.execute(text(statement), params)


def q(engine: AsyncEngine, statement: str) -> list[Any]:
    return asyncio.run(_scalars(engine, statement))


def run(engine: AsyncEngine, statement: str, **params: Any) -> None:
    asyncio.run(_exec(engine, statement, **params))


def refused(engine: AsyncEngine, statement: str, why: str, **params: Any) -> None:
    """The statement is refused by the database, and the refusal names `why`."""
    with pytest.raises(IntegrityError) as caught:
        asyncio.run(_exec(engine, statement, **params))
    assert why in str(caught.value), str(caught.value)


def tables(engine: AsyncEngine) -> list[str]:
    return sorted(
        q(
            engine,
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_name IN ('sdlc_work_items', 'sdlc_events')",
        )
    )


INCIDENT_SQL = (
    "INSERT INTO incidents (id, incident_key, source_event_id, rule_id, product_id, "
    "environment_id, product, environment, entity, grouping_key, title, summary, priority, "
    "tier, status, outcome, close_reason, diagnostic_pack, detection_count, first_seen_at, "
    "last_seen_at, workflow_id, workflow_run_id, decided_by, created_at, updated_at) VALUES "
    "(CAST(:id AS uuid), :key, "
    ":key, 'F01', CAST(:p AS uuid), CAST(:e AS uuid), 'RITESYNC', 'LOCAL_STACK', :entity, "
    ":entity, 'A title', 'A summary', 'HIGH', 'approve', :status, :outcome, :close, "
    "'{}'::jsonb, 1, now(), now(), :wf, 'run-1', 'api', now(), now())"
)
ITEM_SQL = (
    "INSERT INTO sdlc_work_items (id, incident_id, approval_id, work_item_id, idempotency_key, "
    "status, round, approver, requester, approval_reason, repository, base_branch, request, "
    "created_at, updated_at) VALUES (CAST(:id AS uuid), CAST(:incident AS uuid), "
    "CAST(:approval AS uuid), :wi, :key, :status, :round, :approver, 'op@aegis.test', 'Reads "
    "right', 'rite/ritesync', 'main', '{}'::jsonb, now(), now())"
)
EVENT_SQL = (
    "INSERT INTO sdlc_events (event_id, sdlc_work_item_id, type, round, occurred_at, "
    "received_at, payload, outcome, signal_state) VALUES (:id, CAST(:item AS uuid), :type, 1, "
    "now(), now(), CAST(:payload AS jsonb), :outcome, :signal)"
)
TIMELINE_SQL = (
    "INSERT INTO incident_events (id, incident_id, seq, type, occurred_at, actor, actor_type, "
    "data) VALUES (gen_random_uuid(), CAST(:incident AS uuid), :seq, :type, now(), 'sdlc', "
    "'system', '{}'::jsonb)"
)
DELIVERY_SQL = (
    "INSERT INTO notification_deliveries (id, event_id, incident_id, product, environment, kind, "
    "channel, box_id, status, attempts, created_at) VALUES (gen_random_uuid(), :event, "
    "CAST(:incident AS uuid), 'RITESYNC', 'LOCAL_STACK', :kind, 'teams', 'teams-1', 'sent', 1, "
    "now())"
)


def incident(engine: AsyncEngine, id_: str, entity: str, **changes: Any) -> None:
    fields: dict[str, Any] = {
        "id": id_,
        "key": f"INC-{entity}",
        "p": PRODUCT,
        "e": ENVIRONMENT,
        "entity": entity,
        "status": "AWAITING_CODE_FIX",
        "outcome": "no_automatic_action",
        "close": None,
        "wf": f"incident:{id_}",
    } | changes
    run(engine, INCIDENT_SQL, **fields)


def item(engine: AsyncEngine, **changes: Any) -> None:
    fields: dict[str, Any] = {
        "id": ITEM,
        "incident": INCIDENT,
        "approval": APPROVAL,
        "wi": "wi-0001",
        "key": "aegis-code-fix:one",
        "status": "CODING",
        "round": 1,
        "approver": "approver@aegis.test",
    } | changes
    run(engine, ITEM_SQL, **fields)


def event(engine: AsyncEngine, **changes: Any) -> None:
    fields: dict[str, Any] = {
        "id": EVENT,
        "item": ITEM,
        "type": "step",
        "payload": json.dumps({"data": {"step": 1}}),
        "outcome": "applied",
        "signal": "none",
    } | changes
    run(engine, EVENT_SQL, **fields)


def seed_catalog_and_incidents(engine: AsyncEngine) -> None:
    run(
        engine,
        "INSERT INTO products (id, key, name) VALUES (CAST(:p AS uuid), 'RITESYNC', 'RiteSync')",
        p=PRODUCT,
    )
    run(
        engine,
        "INSERT INTO environments (id, product_id, key, display_order, mode) "
        "VALUES (CAST(:e AS uuid), CAST(:p AS uuid), 'LOCAL_STACK', 1, 'shadow')",
        e=ENVIRONMENT,
        p=PRODUCT,
    )
    incident(engine, INCIDENT, "STG_O2C_ORDERS")
    incident(engine, OTHER_INCIDENT, "STG_O2C_LINES")
    incident(
        engine,
        CLOSED_INCIDENT,
        "STG_O2C_HEADERS",
        status="CLOSED",
        outcome="ran_verified",
        close="code_fix_verified",
    )


def test_bad_rows_are_refused_and_the_downgrade_and_upgrade_work_with_data(
    scratch_database: str,
) -> None:
    config = _alembic()
    command.upgrade(config, "head")
    engine = create_async_engine(scratch_database, poolclass=NullPool)
    try:
        assert tables(engine) == ["sdlc_events", "sdlc_work_items"]
        seed_catalog_and_incidents(engine)
        item(engine)
        event(engine)
        event(engine, id="01K00000000000000000000002", type="needs_info", outcome="stale")
        event(
            engine,
            id="01K00000000000000000000003",
            type="merged",
            outcome="ignored",
            signal="pending",
        )
        assert q(engine, "SELECT count(*) FROM sdlc_work_items") == [1]
        assert q(engine, "SELECT count(*) FROM sdlc_events") == [3]
        # defaults of the columns the rows above leave out
        assert q(engine, "SELECT last_event_seq FROM sdlc_work_items") == [0]
        assert q(engine, "SELECT not_reproduced FROM sdlc_work_items") == [False]
        assert q(engine, "SELECT attempts FROM sdlc_work_items") == [0]

        # the rest of what 0059 touches: timeline entries and notices of the code fix
        run(engine, TIMELINE_SQL, incident=INCIDENT, seq=1, type="DETECTED")
        run(engine, TIMELINE_SQL, incident=INCIDENT, seq=2, type="CODE_FIX_QUESTION")
        run(engine, TIMELINE_SQL, incident=INCIDENT, seq=3, type="CODE_FIX_FAILED")
        run(engine, DELIVERY_SQL, event="e-1", incident=INCIDENT, kind="opened")
        run(engine, DELIVERY_SQL, event="e-2", incident=INCIDENT, kind="code_fix_question")
        run(engine, DELIVERY_SQL, event="e-3", incident=INCIDENT, kind="code_fix_failed")

        # --- the work item: checks, NOT NULLs, uniques, foreign key ---
        fresh = {
            "id": "44444444-4444-4444-8444-555555555555",
            "incident": OTHER_INCIDENT,
            "approval": "55555555-5555-4555-8555-666666666666",
            "wi": "wi-0002",
            "key": "aegis-code-fix:two",
        }
        refused(
            engine,
            ITEM_SQL,
            "ck_sdlc_work_items_status",
            **{**_good_item(), **fresh, "status": "BOGUS"},
        )
        refused(
            engine,
            ITEM_SQL,
            "ck_sdlc_work_items_status",
            **{**_good_item(), **fresh, "status": "coding"},
        )
        for bad_round in (0, 4):
            refused(
                engine,
                ITEM_SQL,
                "ck_sdlc_work_items_round",
                **{**_good_item(), **fresh, "round": bad_round},
            )
        refused(
            engine,
            "UPDATE sdlc_work_items SET attempts = -1",
            "ck_sdlc_work_items_attempts",
        )
        refused(engine, ITEM_SQL, "approver", **{**_good_item(), **fresh, "approver": None})
        refused(engine, ITEM_SQL, "idempotency_key", **{**_good_item(), **fresh, "key": None})
        refused(engine, ITEM_SQL, "approval_id", **{**_good_item(), **fresh, "approval": None})
        refused(engine, ITEM_SQL, "incident_id", **{**_good_item(), **fresh, "incident": None})
        refused(
            engine,
            "UPDATE sdlc_work_items SET request = NULL",
            "request",
        )
        refused(
            engine,
            ITEM_SQL,
            "sdlc_work_items_incident_id_fkey",
            **{**_good_item(), **fresh, "incident": str(uuid.uuid4())},
        )
        # unique: the approval, the service's work item id, the idempotency key
        refused(
            engine,
            ITEM_SQL,
            "sdlc_work_items_approval_id_key",
            **{**_good_item(), **fresh, "approval": APPROVAL},
        )
        refused(
            engine,
            ITEM_SQL,
            "sdlc_work_items_work_item_id_key",
            **{**_good_item(), **fresh, "wi": "wi-0001"},
        )
        refused(
            engine,
            ITEM_SQL,
            "sdlc_work_items_idempotency_key_key",
            **{**_good_item(), **fresh, "key": "aegis-code-fix:one"},
        )
        # one active work item per incident; a finished one does not count
        refused(
            engine,
            ITEM_SQL,
            "uq_sdlc_work_items_active_incident",
            **{**_good_item(), **fresh, "incident": INCIDENT},
        )
        item(
            engine,
            **{**fresh, "incident": INCIDENT, "status": "FAILED"},
        )
        assert q(engine, "SELECT count(*) FROM sdlc_work_items") == [
            2
        ]  # one finished beside the active

        # --- the events: checks, NOT NULLs, primary key, foreign key, restrict ---
        more = "01K00000000000000000000009"
        refused(engine, EVENT_SQL, "ck_sdlc_events_outcome", **_good_event(more, outcome="bogus"))
        refused(
            engine, EVENT_SQL, "ck_sdlc_events_signal_state", **_good_event(more, signal="done")
        )
        refused(engine, EVENT_SQL, "payload", **{**_good_event(more), "payload": None})
        refused(engine, EVENT_SQL, "sdlc_events_pkey", **_good_event(EVENT))
        refused(
            engine,
            EVENT_SQL,
            "sdlc_events_sdlc_work_item_id_fkey",
            **_good_event(more, item=str(uuid.uuid4())),
        )
        refused(
            engine, "DELETE FROM sdlc_work_items WHERE id = CAST(:i AS uuid)", "sdlc_events", i=ITEM
        )
        third = {
            "id": "44444444-4444-4444-8444-666666666666",
            "approval": "55555555-5555-4555-8555-777777777777",
            "wi": "wi-0003",
            "key": "aegis-code-fix:three",
        }
        item(
            engine, **{**fresh, **third, "status": "MERGED"}
        )  # on an incident with no timeline entries
        refused(
            engine,
            "DELETE FROM incidents WHERE id = CAST(:i AS uuid)",
            "sdlc_work_items",
            i=OTHER_INCIDENT,
        )
        # nothing refused changed anything
        assert q(engine, "SELECT count(*) FROM sdlc_events") == [3]

        # --- down: both tables go with their rows, and what 0059 added elsewhere ---
        command.downgrade(config, BEFORE)
        assert tables(engine) == []
        assert q(engine, "SELECT type FROM incident_events ORDER BY seq") == ["DETECTED"]
        assert q(engine, "SELECT kind FROM notification_deliveries") == ["opened"]
        assert q(engine, "SELECT close_reason FROM incidents WHERE status = 'CLOSED'") == [
            "action_verified"
        ]
        # the incidents themselves stay
        assert q(engine, "SELECT count(*) FROM incidents") == [3]

        # --- up again: empty tables, the same rules ---
        command.upgrade(config, "head")
        assert tables(engine) == ["sdlc_events", "sdlc_work_items"]
        assert q(engine, "SELECT count(*) FROM sdlc_work_items") == [0]
        assert q(engine, "SELECT count(*) FROM sdlc_events") == [0]
        item(engine)
        event(engine)
        refused(engine, EVENT_SQL, "ck_sdlc_events_outcome", **_good_event(more, outcome="bogus"))
        assert q(engine, "SELECT count(*) FROM incidents") == [3]
    finally:
        asyncio.run(engine.dispose())


def _good_item() -> dict[str, Any]:
    return {
        "id": ITEM,
        "incident": INCIDENT,
        "approval": APPROVAL,
        "wi": "wi-0001",
        "key": "aegis-code-fix:one",
        "status": "CODING",
        "round": 1,
        "approver": "approver@aegis.test",
    }


def _good_event(id_: str, **changes: Any) -> dict[str, Any]:
    return {
        "id": id_,
        "item": ITEM,
        "type": "step",
        "payload": json.dumps({"data": {}}),
        "outcome": "applied",
        "signal": "none",
    } | changes
