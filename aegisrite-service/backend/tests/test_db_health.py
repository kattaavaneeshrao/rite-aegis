"""Database monitoring, against PostgreSQL: the samples are kept for 7 days, the System Health
page's database list, and the facts the commentary is written from."""

from datetime import UTC, datetime, timedelta
from typing import Any

from httpx import AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.integrations.deep_checks import DbSample
from app.integrations.testers import ConnectionResult
from app.models.db_sample import DbSample as DbSampleRow
from app.models.product import Environment, Product
from app.models.system_map import MapVersion
from app.narratives.facts import gather_facts
from app.services.db_samples import add_sample, usual_by_component
from app.signals.probes import ProbeOutcome, ProbeState, ProbeTarget, probe_targets, save_probes
from tests.helpers import auth_headers

PRODUCT, ENVIRONMENT = "RITESYNC", "LOCAL_STACK"
NOW = datetime.now(UTC)


def box(cid: str, name: str, engine: str, username: str = "aegis_ro") -> dict[str, Any]:
    values = {"engine": engine, "host": f"{cid}.example.com", "username": username}
    return {"id": cid, "type": "database", "name": name, "x": 1, "y": 1, "values": values}


async def save_map(
    session_factory: async_sessionmaker[AsyncSession], *boxes: dict[str, Any]
) -> Environment:
    async with session_factory() as session:
        env = (
            await session.execute(
                select(Environment)
                .join(Product, Product.id == Environment.product_id)
                .where(Product.key == PRODUCT, Environment.key == ENVIRONMENT)
            )
        ).scalar_one()
        aegis = {"id": "aegis", "type": "aegis", "name": "Aegis", "x": 1, "y": 1, "values": {}}
        session.add(
            MapVersion(
                environment_id=env.id,
                number=1,
                body={"components": [aegis, *boxes], "links": []},
                tests={},
                saved_by="admin@rite.digital",
                saved_at=NOW,
                reason="Watch the databases",
            )
        )
        await session.commit()
        return env


async def put(
    session_factory: async_sessionmaker[AsyncSession],
    cid: str,
    n: int,
    *,
    ok: bool = True,
    connect: int | None = 50,
    query: int | None = 20,
    used: int | None = 10,
    limit: int | None = 100,
    detail: str | None = None,
) -> None:
    """The n-th sample counting back from now, one a minute."""
    async with session_factory() as session:
        await add_sample(
            session,
            product=PRODUCT,
            environment=ENVIRONMENT,
            component_id=cid,
            at=NOW - timedelta(minutes=n),
            ok=ok,
            connect_ms=connect,
            query_ms=query,
            sessions_used=used,
            sessions_max=limit,
            detail=detail,
        )
        await session.commit()


async def fetch(
    client: AsyncClient, query: str = "product=RITESYNC&environment=LOCAL_STACK"
) -> Response:
    headers = await auth_headers(client, "Operator")
    return await client.get(f"/api/v1/health/databases?{query}", headers=headers)


# --- Seven days, no more ---


async def test_writing_a_sample_prunes_that_components_rows_older_than_7_days(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    async with session_factory() as session:
        for cid, days in (("ctl", 8), ("ctl", 6), ("other", 8)):
            await add_sample(
                session,
                product=PRODUCT,
                environment=ENVIRONMENT,
                component_id=cid,
                at=NOW - timedelta(days=days),
                ok=True,
            )
        await session.commit()
        # Nothing was written for `ctl` since: its 8-day-old row goes with the next sample.
        await add_sample(
            session, product=PRODUCT, environment=ENVIRONMENT, component_id="ctl", at=NOW, ok=True
        )
        await session.commit()
        kept = (
            await session.execute(
                select(DbSampleRow.component_id, func.count()).group_by(DbSampleRow.component_id)
            )
        ).all()
    # `ctl`: the 6-day-old and the new one; `other` isn't touched by another box's write.
    assert sorted(tuple(r) for r in kept) == [("ctl", 2), ("other", 1)]


async def test_a_saved_probe_writes_its_sample_and_a_port_only_one_has_no_timings(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    env = await save_map(session_factory, box("ctl", "RiteSync DB", "Oracle"))
    [target] = probe_targets(
        PRODUCT, ENVIRONMENT, env.id, {"components": [box("ctl", "x", "Oracle")]}
    )
    assert isinstance(target, ProbeTarget)
    deep = ProbeOutcome(
        target,
        ConnectionResult(True, "Signed in", 90),
        ProbeState(),
        NOW,
        sample=DbSample(60, 20, 7, 100),
    )
    port_only = ProbeOutcome(
        target, ConnectionResult(False, "No answer within 8 s", 8000), ProbeState(), NOW
    )
    await save_probes(session_factory, [deep])
    await save_probes(session_factory, [port_only])
    async with session_factory() as session:
        rows = (await session.scalars(select(DbSampleRow).order_by(DbSampleRow.ok.desc()))).all()
    assert [(r.ok, r.connect_ms, r.query_ms, r.sessions_used, r.sessions_max) for r in rows] == [
        (True, 60, 20, 7, 100),
        (False, None, None, None, None),
    ]
    assert rows[1].detail == "No answer within 8 s"


async def test_the_usual_response_is_the_median_of_answering_samples_of_the_last_7_days(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    for n in range(19):
        await put(session_factory, "ctl", n)
    async with session_factory() as session:
        assert (await usual_by_component(session, NOW, product=PRODUCT))[
            (ENVIRONMENT, "ctl")
        ] is None
    await put(session_factory, "ctl", 19)
    await put(session_factory, "ctl", 20, ok=False, connect=None, query=None)  # not counted
    await put(session_factory, "ctl", 21, connect=5000)  # a bad minute, one among many
    async with session_factory() as session:
        found = await usual_by_component(session, NOW, product=PRODUCT, environment=ENVIRONMENT)
        assert found == {(ENVIRONMENT, "ctl"): 70}
        assert await usual_by_component(session, NOW, product=PRODUCT, environment="OTHER") == {}


# --- GET /health/databases ---


async def test_the_list_is_the_saved_maps_database_boxes_with_the_agreed_fields(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    await save_map(
        session_factory,
        box("ctl", "RiteSync DB", "Oracle"),
        box("aegis-db", "Aegis DB", "PostgreSQL"),
        box("fab", "Fabric lake", "Fabric", username=""),
        box("new", "Not probed yet", "MySQL"),
        {"id": "web", "type": "frontend", "name": "Web", "x": 1, "y": 1, "values": {}},
    )
    for n in range(1, 41):  # 40 ordinary samples: usual 70 ms
        await put(session_factory, "ctl", n)
    await put(session_factory, "ctl", 0, connect=300, query=110)  # now: 410 ms
    for n in range(1, 4):
        await put(session_factory, "aegis-db", n, used=40)
    await put(session_factory, "aegis-db", 0, used=91, detail="Signed in as aegis_ro")
    await put(session_factory, "fab", 0, connect=None, query=None, used=None, limit=None)

    response = await fetch(db_client)
    assert response.status_code == 200
    data = {d["id"]: d for d in response.json()["data"]}
    assert list(data) == ["ctl", "aegis-db", "fab", "new"]  # the map's order

    ctl = data["ctl"]
    assert set(ctl) == {
        "id", "name", "engine", "deep", "status", "last_at", "connect_ms", "query_ms",
        "response_ms", "usual_ms", "ratio", "sessions_used", "sessions_max", "sessions_pct",
        "own_sessions", "detail", "sessions_note", "series",
    }  # fmt: skip
    assert (ctl["name"], ctl["engine"], ctl["deep"], ctl["status"]) == (
        "RiteSync DB",
        "Oracle",
        True,
        "slow",
    )
    assert (ctl["connect_ms"], ctl["query_ms"], ctl["response_ms"]) == (300, 110, 410)
    assert (ctl["usual_ms"], ctl["ratio"]) == (70, 5.9)
    assert (ctl["sessions_used"], ctl["sessions_max"], ctl["sessions_pct"]) == (10, 100, 10.0)
    assert len(ctl["series"]) == 41 and ctl["last_at"] == ctl["series"][-1]["at"]
    assert ctl["series"][0]["at"] < ctl["series"][-1]["at"]  # oldest first
    assert set(ctl["series"][-1]) == {"at", "response_ms", "sessions_pct", "ok"}
    assert (ctl["series"][-1]["response_ms"], ctl["series"][-1]["ok"]) == (410, True)

    pool = data["aegis-db"]
    assert (pool["status"], pool["sessions_pct"], pool["usual_ms"]) == ("pool_high", 91.0, None)
    assert pool["detail"] == "Signed in as aegis_ro"

    assert [d["sessions_note"] for d in data.values()] == [None, None, None, None]

    port_only = data["fab"]
    assert (port_only["deep"], port_only["status"], port_only["response_ms"]) == (False, "ok", None)

    waiting = data["new"]
    assert (waiting["status"], waiting["last_at"], waiting["series"]) == ("waiting", None, [])


async def test_a_database_that_stopped_answering_is_down_and_the_series_is_capped(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    await save_map(session_factory, box("ctl", "RiteSync DB", "Oracle"))
    async with session_factory() as session:
        for n in range(1, 131):
            await add_sample(
                session,
                product=PRODUCT,
                environment=ENVIRONMENT,
                component_id="ctl",
                at=NOW - timedelta(minutes=n),
                ok=True,
                connect_ms=50,
                query_ms=20,
            )
        await add_sample(
            session,
            product=PRODUCT,
            environment=ENVIRONMENT,
            component_id="ctl",
            at=NOW,
            ok=False,
            detail="Oracle refused aegis_ro: ORA-01017",
        )
        await session.commit()
    [ctl] = (await fetch(db_client)).json()["data"]
    assert (ctl["status"], ctl["response_ms"], ctl["deep"]) == ("down", None, True)
    assert ctl["detail"] == "Oracle refused aegis_ro: ORA-01017"
    assert len(ctl["series"]) == 120 and ctl["series"][-1]["ok"] is False
    assert ctl["series"][-1]["response_ms"] is None


async def test_the_route_checks_its_query_like_the_other_health_routes(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    assert (await fetch(db_client, "product=RITESYNC&environment=NOPE_ENV")).status_code == 404
    assert (await fetch(db_client, "product=bad key&environment=LOCAL_STACK")).status_code == 422
    # A known environment with no saved map has no database boxes: an empty list, not a 404.
    ok = await fetch(db_client)
    assert (ok.status_code, ok.json()["data"]) == (200, [])
    unsigned = await db_client.get("/api/v1/health/databases?product=RITESYNC&environment=X")
    assert unsigned.status_code in (401, 403)


# --- The commentary's facts ---


async def test_the_facts_list_the_databases_and_their_status(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    await save_map(session_factory, box("ctl", "RiteSync DB", "Oracle"))
    for n in range(1, 31):
        await put(session_factory, "ctl", n)
    await put(session_factory, "ctl", 0, connect=300, query=110)
    async with session_factory() as session:
        facts = await gather_facts(
            session, PRODUCT, ENVIRONMENT, since=NOW - timedelta(hours=8), now=NOW
        )
    assert facts["databases"] == [
        {
            "name": "RiteSync DB",
            "engine": "Oracle",
            "status": "slow",
            "response_ms": 410,
            "usual_ms": 70,
            "ratio": 5.9,
            "sessions_pct": 10.0,
        }
    ]


async def test_a_deep_box_that_cannot_read_its_connections_says_what_to_grant(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    await save_map(
        session_factory,
        box("ora", "Oracle DB", "Oracle"),
        box("mssql", "SQL Server DB", "SQL Server"),
        box("pg", "Postgres DB", "PostgreSQL"),
        box("fab", "Fabric lake", "Fabric", username=""),
        box("port", "Fell back to its port", "MySQL"),
        box("down", "Was readable, now down", "PostgreSQL"),
    )
    await put(session_factory, "ora", 0, used=None, limit=None)
    await put(session_factory, "mssql", 1, used=None, limit=None)
    await put(session_factory, "pg", 0)  # readable
    await put(session_factory, "fab", 0, connect=None, query=None, used=None, limit=None)
    await put(session_factory, "port", 0, connect=None, query=None, used=None, limit=None)
    await put(session_factory, "down", 1, used=None, limit=None)  # its latest answer: unreadable
    await put(session_factory, "down", 0, ok=False, connect=None, query=None, used=None, limit=None)

    data = {d["id"]: d for d in (await fetch(db_client)).json()["data"]}
    assert data["ora"]["sessions_note"] == (
        "Connection use can't be read: grant SELECT on v_$session and v_$parameter to this user"
    )
    assert data["mssql"]["sessions_note"] == (
        "Connection use can't be read: grant VIEW SERVER STATE to this user"
    )
    assert data["pg"]["sessions_note"] is None  # read fine
    assert data["fab"]["sessions_note"] is None  # not deep: only the port is checked
    assert (data["port"]["deep"], data["port"]["sessions_note"]) == (False, None)
    assert data["down"]["status"] == "down"
    assert data["down"]["sessions_note"].startswith(
        "Connection use can't be read: grant pg_monitor"
    )
    assert data["ora"]["sessions_used"] is None  # the other fields are as before
