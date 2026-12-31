"""Global search (the Ctrl+K bar), against PostgreSQL: what matches, how it ranks, and that people
are only found by Admins."""

import uuid
from datetime import UTC, datetime
from typing import Any

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.incident import Incident
from app.models.product import Environment, Product
from app.models.sdlc import SdlcWorkItem
from app.models.system_map import MapVersion
from app.services.search import match_score
from tests.helpers import auth_headers
from tests.incident_helpers import raise_incident
from tests.people_helpers import add_with_password

NOW = datetime.now(UTC)


def test_exact_beats_prefix_beats_inside_and_none_scores_zero() -> None:
    kw: dict[str, Any] = {"exact": 100, "prefix": 80, "inside": 50}
    assert match_score("f01", "F01", **kw) == 100
    assert match_score("f0", "F01 stalled", **kw) == 80
    assert match_score("stall", "The F01 stalled", **kw) == 50
    assert match_score("zzz", "F01", **kw) == 0
    assert match_score("zzz", None, **kw) == 0


async def seed(session_factory: async_sessionmaker[AsyncSession]) -> dict[str, Any]:
    ref_id, _ = await raise_incident(
        session_factory,
        summary="Loader stalled on GL_JE_LINES",
        diagnostic_pack={"error": "ORA-01555 snapshot too old"},
    )
    other_id, _ = await raise_incident(
        session_factory,
        entity="OTHER_TABLE",
        summary="Something else entirely",
    )
    async with session_factory() as session:
        incident = await session.get(Incident, uuid.UUID(ref_id))
        assert incident is not None
        approval = uuid.uuid4()
        session.add(
            SdlcWorkItem(
                id=uuid.uuid4(),
                incident_id=incident.id,
                approval_id=approval,
                work_item_id="wi-search-1",
                idempotency_key=f"aegis-code-fix:{approval}",
                status="PR_OPEN",
                round=1,
                mr_url="https://github.com/rite/ritesync/pull/4242",
                approver="a@aegis.test",
                requester="b@aegis.test",
                approval_reason="ok",
                repository="rite/ritesync",
                base_branch="main",
                request={},
                attempts=0,
                last_event_seq=0,
            )
        )
        env = (
            await session.execute(
                select(Environment)
                .join(Product, Product.id == Environment.product_id)
                .where(Product.key == "RITESYNC", Environment.key == "LOCAL_STACK")
            )
        ).scalar_one()
        aegis = {"id": "aegis", "type": "aegis", "name": "Aegis", "x": 1, "y": 1, "values": {}}
        loader = {
            "id": "loader1",
            "type": "service",
            "name": "Quokka Loader",
            "x": 2,
            "y": 2,
            "values": {},
        }
        session.add(
            MapVersion(
                environment_id=env.id,
                number=1,
                body={"components": [aegis, loader], "links": []},
                tests={},
                saved_by="admin@rite.digital",
                saved_at=NOW,
                reason="Map it",
            )
        )
        await session.commit()
        key = incident.incident_key
    return {"ref_id": ref_id, "other_id": other_id, "key": key}


async def found(client: AsyncClient, headers: dict[str, str], q: str) -> list[dict[str, Any]]:
    resp = await client.get("/api/v1/search", params={"q": q}, headers=headers)
    assert resp.status_code == 200, resp.text
    data: list[dict[str, Any]] = resp.json()["data"]
    return data


async def test_search_needs_a_sign_in(db_client: AsyncClient, seeded_catalog: None) -> None:
    resp = await db_client.get("/api/v1/search", params={"q": "x"})
    assert resp.status_code == 401


async def test_blank_query_finds_nothing(db_client: AsyncClient, seeded_catalog: None) -> None:
    headers = await auth_headers(db_client, "Operator")
    assert await found(db_client, headers, "   ") == []


async def test_an_incident_is_found_by_its_reference_with_that_ranked_first(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
) -> None:
    info = await seed(session_factory)
    headers = await auth_headers(db_client, "Operator")
    hits = await found(db_client, headers, info["key"].lower())
    assert [(h["kind"], h["id"]) for h in hits] == [("incident", info["ref_id"])]
    assert hits[0]["score"] == 100
    # Partial reference ("INC-F01") finds both incidents.
    assert {h["id"] for h in await found(db_client, headers, "INC-F01")} == {
        info["ref_id"],
        info["other_id"],
    }


async def test_incident_text_ranks_above_error_text(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
) -> None:
    info = await seed(session_factory)
    headers = await auth_headers(db_client, "Operator")
    [by_summary] = [h for h in await found(db_client, headers, "GL_JE") if h["kind"] == "incident"]
    assert by_summary["id"] == info["ref_id"] and by_summary["score"] > 25
    [by_error] = await found(db_client, headers, "ORA-01555")
    assert by_error["id"] == info["ref_id"] and by_error["score"] == 25
    # "_" is literal, not a wildcard.
    assert await found(db_client, headers, "GL_JE_LINEX") == []


async def test_a_pull_request_is_found_by_number_or_url(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
) -> None:
    info = await seed(session_factory)
    headers = await auth_headers(db_client, "Operator")
    for q in ("#4242", "PR 4242", "4242", "ritesync/pull/4242"):
        [hit] = [h for h in await found(db_client, headers, q) if h["kind"] == "pull_request"]
        assert hit["incident_id"] == info["ref_id"]
        assert hit["id"] == "https://github.com/rite/ritesync/pull/4242"
    assert [h for h in await found(db_client, headers, "#424") if h["kind"] == "pull_request"] == []


async def test_applications_environments_and_map_components(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
) -> None:
    await seed(session_factory)
    headers = await auth_headers(db_client, "OnCall")
    hits = await found(db_client, headers, "ritesync local_stack")
    envs = [h for h in hits if h["kind"] == "environment"]
    assert [(h["product"], h["environment"]) for h in envs] == [("RITESYNC", "LOCAL_STACK")]
    apps = [h for h in await found(db_client, headers, "ritesync") if h["kind"] == "application"]
    assert [h["product"] for h in apps] == ["RITESYNC"]
    [comp] = await found(db_client, headers, "quokka")
    assert (comp["kind"], comp["component_id"], comp["product"], comp["environment"]) == (
        "component",
        "loader1",
        "RITESYNC",
        "LOCAL_STACK",
    )


async def test_people_are_found_by_admins_only(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
) -> None:
    await add_with_password(session_factory, "zanzibar@aegis.test", ["Operator"])
    admin = await auth_headers(db_client, "Admin")
    [person] = [h for h in await found(db_client, admin, "zanzibar") if h["kind"] == "person"]
    assert person["id"] == "zanzibar@aegis.test"
    for role in ("Operator", "OnCall", "SecOps", "CodeOwner"):
        headers = await auth_headers(db_client, role)
        assert await found(db_client, headers, "zanzibar") == []


async def test_results_are_capped_at_twenty_and_ranked(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
) -> None:
    for n in range(25):
        await raise_incident(session_factory, entity=f"TABLE_{n}")
    headers = await auth_headers(db_client, "Operator")
    hits = await found(db_client, headers, "INC-F01")
    assert len(hits) == 20
    assert [h["score"] for h in hits] == sorted((h["score"] for h in hits), reverse=True)
    resp = await db_client.get("/api/v1/search", params={"q": "INC", "limit": 21}, headers=headers)
    assert resp.status_code == 422
