"""The System Health page's probes: the System Map's monitored components with an address, and
what their last probe saw (story M-07), against PostgreSQL."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.models.incident import Incident
from app.models.product import Environment, Product
from app.models.system_map import ComponentProbe, MapVersion
from tests.helpers import auth_headers

PRODUCT, ENVIRONMENT = "RITESYNC", "LOCAL_STACK"


def component(cid: str, ctype: str, name: str, **values: Any) -> dict[str, Any]:
    return {"id": cid, "type": ctype, "name": name, "x": 1, "y": 1, "values": values}


async def environment_of(session: AsyncSession) -> Environment:
    return (
        await session.execute(
            select(Environment)
            .join(Product, Product.id == Environment.product_id)
            .where(Product.key == PRODUCT, Environment.key == ENVIRONMENT)
        )
    ).scalar_one()


async def save_map(
    session_factory: async_sessionmaker[AsyncSession], *boxes: dict[str, Any]
) -> Environment:
    async with session_factory() as session:
        env = await environment_of(session)
        session.add(
            MapVersion(
                environment_id=env.id,
                number=1,
                body={"components": list(boxes), "links": []},
                tests={},
                saved_by="admin@rite.digital",
                saved_at=datetime.now(UTC),
                reason="Probe the product",
            )
        )
        await session.commit()
        return env


async def probed(
    session_factory: async_sessionmaker[AsyncSession],
    env: Environment,
    cid: str,
    *,
    ok: bool,
    failures: int = 0,
    ago: timedelta = timedelta(seconds=20),
) -> None:
    async with session_factory() as session:
        session.add(
            ComponentProbe(
                environment_id=env.id,
                component_id=cid,
                ok=ok,
                detail="HTTP 200" if ok else "Connection refused",
                latency_ms=42,
                failures=failures,
                interval_seconds=60,
                # The time now, not when pytest loaded this file: a full run takes minutes,
                # and a probe older than four minutes reads as not checked.
                checked_at=datetime.now(UTC) - ago,
            )
        )
        await session.commit()


async def fetch(client: AsyncClient) -> list[dict[str, Any]]:
    headers = await auth_headers(client, "Operator")
    resp = await client.get(
        "/api/v1/health/probes",
        params={"product": PRODUCT, "environment": ENVIRONMENT},
        headers=headers,
    )
    assert resp.status_code == 200
    data: list[dict[str, Any]] = resp.json()["data"]
    return data


async def test_no_saved_map_has_no_probes(db_client: AsyncClient) -> None:
    assert await fetch(db_client) == []


async def test_each_addressed_component_is_listed_without_secrets_or_databases(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    env = await save_map(
        session_factory,
        component("web", "frontend", "Web app", url="https://u:pw@app.example.com/home?token=s"),
        component("api", "backend", "API", health_url="https://api.example.com/health"),
        component("db", "database", "Orders DB", engine="postgresql", host="db.example.com"),
        component("note", "backend", "No address"),
    )
    await probed(session_factory, env, "web", ok=True)
    await probed(session_factory, env, "api", ok=False, failures=2)

    rows = await fetch(db_client)

    assert [r["id"] for r in rows] == ["web", "api"]
    web, api = rows
    assert (web["kind"], web["status"], web["response_ms"]) == ("frontend", "up", 42)
    assert web["address"] == "https://app.example.com/home"
    assert "token" not in str(web) and "pw" not in str(web)
    assert (api["status"], api["failures"], api["detail"]) == ("down", 2, "Connection refused")
    assert api["failures_before_incident"] == settings.probe_failures_before_incident
    assert (api["interval_seconds"], api["incident_id"]) == (60, None)


async def test_a_component_never_probed_or_probed_long_ago_is_not_checked(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    env = await save_map(
        session_factory,
        component("web", "frontend", "Web app", url="https://app.example.com"),
        component("api", "backend", "API", health_url="https://api.example.com/health"),
    )
    await probed(session_factory, env, "api", ok=True, ago=timedelta(hours=2))

    web, api = await fetch(db_client)

    assert (web["status"], web["checked_at"], web["response_ms"]) == ("not_checked", None, None)
    assert api["status"] == "not_checked"
    assert api["checked_at"] is not None


async def test_the_open_incident_raised_for_a_probe_is_linked(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    env = await save_map(
        session_factory,
        component("api", "backend", "API", health_url="https://api.example.com/health"),
    )
    await probed(session_factory, env, "api", ok=False, failures=5)
    incident_id = uuid.uuid4()
    async with session_factory() as session:
        session.add(
            Incident(
                id=incident_id,
                incident_key="k1",
                source_event_id="e1",
                rule_id="U01",
                product_id=env.product_id,
                environment_id=env.id,
                product=PRODUCT,
                environment=ENVIRONMENT,
                entity="API",
                grouping_key="g1",
                title="API isn't answering",
                summary="s",
                priority="HIGH",
                tier="investigate",
                status="OPEN",
                outcome="pending",
                diagnostic_pack={"evidence": [{"component": "map/api", "line": "down"}]},
                first_seen_at=datetime.now(UTC),
                last_seen_at=datetime.now(UTC),
                workflow_id="w",
                workflow_run_id="r",
            )
        )
        await session.commit()

    [api] = await fetch(db_client)

    assert api["incident_id"] == str(incident_id)
