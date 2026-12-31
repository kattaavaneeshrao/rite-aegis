"""Similar incidents (story 24). The incident page's panel lists earlier incidents from Aegis's
own history only (23 Oct), each with why it matched and a link. kb's similar incidents and the
pack's past fixes still reach the agents, which read them as knowledge.
"""

import uuid
from typing import Any

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.deps import get_knowledge
from app.knowledge import KnowledgeService
from app.knowledge.client import KnowledgeClient
from app.knowledge.fallback import past_fixes_from_pack
from app.knowledge.types import CATALOG, DATABASE, KNOWLEDGE_BASE
from app.main import app
from tests.helpers import auth_headers
from tests.incident_helpers import raise_incident
from tests.test_plan_proposals import f04

PRODUCT_ID = uuid.UUID("7b0d3c6e-2a51-4f0e-9a4b-3c2d1e0f9a88")


def kb(handler: Any) -> KnowledgeClient:
    return KnowledgeClient(base_url="http://kb.test", transport=httpx.MockTransport(handler))


async def test_kbs_reasons_and_link_reach_the_panel() -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[
                {
                    "document_id": str(uuid.uuid4()),
                    "external_ref": "fix:seed-f04-stallion-prod-2404",
                    "title": "Seeded from the error document: F04 ...",
                    "url": "https://kb.test/docs/1",
                    "score": 0.8,
                    "key_score": 1.0,
                    "vector_score": 0.5,
                    "reasons": ["same rule F04", "similar error text (0.50)"],
                    "summary": "Deleted the leftover .xdm, then an initial load.",
                    "resolution_type": "action",
                    "verification_outcome": "unverified",
                }
            ],
        )

    [found] = await kb(answer).similar_incidents(PRODUCT_ID, rule_code="F04")
    assert found.reasons == ["same rule F04", "similar error text (0.50)"]
    assert (found.url, found.seeded, found.source) == (
        "https://kb.test/docs/1",
        True,
        KNOWLEDGE_BASE,
    )


def test_the_packs_past_fixes_answer_for_their_rule_only() -> None:
    fixes = past_fixes_from_pack("RITESYNC", "F04")
    assert len(fixes) == 3 and all(f.ref.startswith("fix:seed-f04") for f in fixes)
    assert all(f.seeded and f.reasons == ["same rule F04"] and f.source == CATALOG for f in fixes)
    assert past_fixes_from_pack("RITESYNC", None) == []
    assert past_fixes_from_pack("RITESYNC", "F99") == []


# --- against PostgreSQL -----------------------------------------------------------------------


@pytest.fixture
def kb_watched(session_factory: async_sessionmaker[AsyncSession]) -> Any:
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        return httpx.Response(200, json=[])

    app.dependency_overrides[get_knowledge] = lambda: KnowledgeService(
        session_factory, client=kb(answer), timeout_seconds=1
    )
    yield asked
    app.dependency_overrides.pop(get_knowledge, None)


async def test_the_panel_lists_earlier_incidents_from_the_history_only(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    kb_watched: list[str],
) -> None:
    same_rule, _ = await raise_incident(session_factory, **f04(entity="PO_LINES_ALL"))
    same_table, _ = await raise_incident(session_factory, entity="PO_HEADERS_ALL")
    await raise_incident(session_factory, entity="AP_INVOICES_ALL")  # neither: not listed
    incident_id, _ = await raise_incident(session_factory, **f04())
    headers = await auth_headers(db_client, "OnCall")

    resp = await db_client.get(f"/api/v1/incidents/{incident_id}/similar", headers=headers)

    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["note"] is None
    listed = {i["incident_id"]: i for i in data["incidents"]}
    assert set(listed) == {same_rule, same_table}  # never itself, never a seeded example
    assert listed[same_rule]["reasons"] == ["same rule F04"]
    assert listed[same_table]["reasons"] == ["same table PO_HEADERS_ALL"]
    assert all(
        i["source"] == DATABASE and not i["seeded"] and i["environment"] == "LOCAL_STACK"
        for i in listed.values()
    )
    assert all(i["last_seen_at"] for i in listed.values())
    assert kb_watched == []  # the knowledge base isn't asked

    one = await db_client.get(f"/api/v1/incidents/{incident_id}/similar?limit=1", headers=headers)
    assert len(one.json()["data"]["incidents"]) == 1


async def test_a_first_of_its_kind_has_no_similar_incidents(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
) -> None:
    incident_id, _ = await raise_incident(session_factory, **f04())
    headers = await auth_headers(db_client, "OnCall")

    resp = await db_client.get(f"/api/v1/incidents/{incident_id}/similar", headers=headers)

    assert resp.json()["data"] == {"incidents": [], "note": None}
