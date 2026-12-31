"""Diagnose's two new read-only tools (Aegis v2 B3): `probe_status` and `db_activity`, against
PostgreSQL. They read what the signals service stored; the backend never signs in to a database."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.db_sample import DbActivity, DbSample
from app.models.product import Environment, Product
from app.models.system_map import ComponentProbe, MapVersion
from app.solution.context import SolutionContext, gather_context
from app.solution.draft import STEP_SCHEMA
from app.solution.tools import TOOLS, InvestigationTools
from tests.incident_helpers import raise_incident
from tests.test_diagnose_scope import BODY, pack
from tests.test_solution_activity import activities


async def setup(
    session_factory: async_sessionmaker[AsyncSession],
) -> tuple[InvestigationTools, SolutionContext, Environment]:
    async with session_factory() as session:
        env = (
            await session.execute(
                select(Environment)
                .join(Product, Product.id == Environment.product_id)
                .where(Product.key == "RITESYNC", Environment.key == "LOCAL_STACK")
            )
        ).scalar_one()
        session.add(
            MapVersion(
                environment_id=env.id,
                number=1,
                body=BODY,
                tests={},
                saved_by="admin@rite.digital",
                saved_at=datetime.now(UTC),
                reason="Linked boxes",
            )
        )
        await session.commit()
    incident_id, _ = await raise_incident(
        session_factory, rule="F01", entity="STG_O2C_ORDERS", diagnostic_pack=pack("ritesync-api")
    )
    solver = activities(session_factory)
    context = await gather_context(session_factory, solver.knowledge, uuid.UUID(incident_id))
    assert context is not None
    return InvestigationTools(session_factory, solver.knowledge), context, env


async def test_the_tools_are_offered_to_the_loop() -> None:
    assert "probe_status" in TOOLS and "db_activity" in TOOLS
    assert "probe_status" in STEP_SCHEMA["properties"]["tool"]["enum"]
    assert "box" in STEP_SCHEMA["properties"]["arguments"]["properties"]


async def test_probe_status_lists_the_latest_probe_of_each_box_nearest_first(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    tools, context, env = await setup(session_factory)
    now = datetime.now(UTC)
    async with session_factory() as session:
        session.add_all(
            [
                ComponentProbe(
                    environment_id=env.id,
                    component_id="db",
                    ok=False,
                    detail="PostgreSQL refused app: password authentication failed",
                    latency_ms=12,
                    failures=4,
                    failing_since=now - timedelta(minutes=6),
                    interval_seconds=60,
                    checked_at=now - timedelta(seconds=20),
                ),
                ComponentProbe(
                    environment_id=env.id,
                    component_id="ui",
                    ok=True,
                    detail="HTTP 200",
                    latency_ms=80,
                    failures=0,
                    interval_seconds=60,
                    checked_at=now - timedelta(seconds=30),
                ),
            ]
        )
        await session.commit()

    text = await tools.run("probe_status", {}, context)

    lines = text.splitlines()
    # The incident's own box and its linked boxes come first; the queue is last, never probed.
    assert lines[0].startswith("- API (backend) [origin]: not probed")
    assert "- DB (database) [linked (Reads from)]: NOT answering since" in lines[1]
    assert "4 failed probes" in lines[1] and "password authentication failed" in lines[1]
    assert "- UI (frontend) [linked]: answering: HTTP 200" in lines[2]
    assert lines[3].startswith("- QUEUE (bus): not probed")

    only = await tools.run("probe_status", {"box": "db"}, context)
    assert only.count("\n") == 0 and only.startswith("- DB")
    assert "No box on the System Map is named like 'nope'" in await tools.run(
        "probe_status", {"box": "nope"}, context
    )


async def test_db_activity_shows_sessions_slow_queries_and_the_note(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    tools, context, _ = await setup(session_factory)
    now = datetime.now(UTC)
    sessions: list[dict[str, Any]] = [
        {
            "user": "app",
            "application": "orders-api",
            "state": "active",
            "wait": "Lock transactionid",
            "seconds": 41.2,
            "query": "UPDATE orders SET status = ? WHERE id = ?",
        }
    ]
    slow: list[dict[str, Any]] = [
        {
            "query": "SELECT * FROM orders o JOIN lines l ON l.order_id = o.id",
            "calls": 1200,
            "mean_ms": 250.5,
            "total_ms": 300600.0,
        }
    ]
    async with session_factory() as session:
        session.add(
            DbSample(
                product="RITESYNC",
                environment="LOCAL_STACK",
                component_id="db",
                at=now - timedelta(seconds=30),
                ok=True,
                connect_ms=12,
                query_ms=3,
                sessions_used=91,
                sessions_max=100,
            )
        )
        session.add(
            DbActivity(
                product="RITESYNC",
                environment="LOCAL_STACK",
                component_id="db",
                at=now - timedelta(seconds=30),
                sessions=sessions,
                slow_queries=slow,
                note="slow queries are not available: pg_stat_statements is not installed",
            )
        )
        await session.commit()

    text = await tools.run("db_activity", {}, context)

    assert text.startswith("Database box DB (PostgreSQL):")
    assert "91/100 sessions in use" in text and "sign-in 12 ms, query 3 ms" in text
    assert "- app / orders-api / active / Lock transactionid / 41.2 s: UPDATE orders SET" in text
    assert "- 1200 calls, mean 250.5 ms, total 300600.0 ms: SELECT * FROM orders" in text
    assert "Note: slow queries are not available: pg_stat_statements" in text


async def test_db_activity_says_plainly_when_nothing_was_collected_or_there_is_no_database(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    tools, context, _ = await setup(session_factory)
    text = await tools.run("db_activity", {"box": "db"}, context)
    assert "No sessions or queries have been collected for it" in text
    assert "read-only user" in text
    assert "No database box on the System Map is named like 'orders'" in await tools.run(
        "db_activity", {"box": "orders"}, context
    )


async def test_without_a_map_the_tools_say_so(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, _ = await raise_incident(session_factory)
    solver = activities(session_factory)
    context = await gather_context(session_factory, solver.knowledge, uuid.UUID(incident_id))
    assert context is not None
    tools = InvestigationTools(session_factory, solver.knowledge)
    assert "no monitored boxes" in await tools.run("probe_status", {}, context)
    assert "no database box" in await tools.run("db_activity", {}, context)
