"""The knowledge tools (story 18, decision G11): kb when it answers, the catalog and Postgres
when it doesn't, and never an error for a kb problem."""

import asyncio
import json
import uuid
from typing import Any

import httpx
import jwt
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.knowledge import KnowledgeService
from app.knowledge.client import (
    SEARCH_ROUTE,
    SIMILAR_INCIDENTS_ROUTE,
    KnowledgeClient,
    service_token,
)
from app.knowledge.fallback import CatalogSearch
from app.knowledge.service import NOTHING_RELEVANT
from app.knowledge.types import CATALOG, DATABASE, KB_UNAVAILABLE, KNOWLEDGE_BASE
from tests.incident_helpers import raise_incident
from tests.test_document_rules import DOCUMENT_ERRORS

PRODUCT_ID = uuid.UUID("7b0d3c6e-2a51-4f0e-9a4b-3c2d1e0f9a88")
F03_TEXT = (
    "Error While Creating The Data Model: PublicReportService::validateSession Failure: "
    "due to invalid BIPSessionToken [25335BB02406ED96BE2393CCDC61F2C5]"
)
KB_PASSAGE = {
    "citation_id": "c1",
    "chunk_id": str(uuid.uuid4()),
    "document_id": str(uuid.uuid4()),
    "external_ref": "catalog/F03",
    "title": "Invalid BIPSessionToken",
    "url": None,
    "version": None,
    "doc_type": "catalog",
    "heading_path": "",
    "content": "Re-queue the table with its current load type (runbook R2).",
    "token_count": 14,
    "score": 0.83,
}


def kb(handler: Any) -> KnowledgeClient:
    return KnowledgeClient(base_url="http://kb.test", transport=httpx.MockTransport(handler))


def service(client: KnowledgeClient, timeout: float = 1.0) -> KnowledgeService:
    """A service whose product lookup needs no database."""
    svc = KnowledgeService(None, client=client, timeout_seconds=timeout)  # type: ignore[arg-type]
    svc._product_ids["RITESYNC"] = PRODUCT_ID
    return svc


# --- the token kb trusts ----------------------------------------------------------------------


def test_the_service_token_names_the_product_scope_and_groups_kb_checks() -> None:
    token = service_token(PRODUCT_ID, "aegis-detection", now=1_760_000_000)
    claims = jwt.decode(
        token,
        settings.kb_jwt_secret,
        algorithms=["HS256"],
        audience=settings.kb_jwt_audience,
        issuer=settings.kb_jwt_issuer,
        options={"verify_exp": False},
    )
    assert claims["sub"] == "aegis-detection"
    assert claims["product_ids"] == [str(PRODUCT_ID)]
    assert (claims["scopes"], claims["groups"]) == (["kb.read"], ["aegis-ops"])
    assert claims["exp"] - claims["iat"] == 60


# --- the client -------------------------------------------------------------------------------


async def test_search_calls_kbs_route_on_the_configured_base_url() -> None:
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200, json={"passages": [KB_PASSAGE], "insufficient_evidence": False, "stats": {}}
        )

    [passage] = await kb(answer).search(
        PRODUCT_ID, F03_TEXT, rule_code="F03", entity="AP_INVOICES_ALL", component="loader"
    )
    assert (passage.ref, passage.source, passage.kind, passage.score) == (
        "catalog/F03",
        KNOWLEDGE_BASE,
        "catalog",
        0.83,
    )
    [request] = seen
    assert str(request.url) == "http://kb.test" + SEARCH_ROUTE.format(product_id=PRODUCT_ID)
    assert request.headers["Authorization"].startswith("Bearer ")
    body = json.loads(request.content)
    assert body["profile"] == "fix_suggestion"
    assert body["incident"] == {
        "rule_id": "F03",
        "entity_id": "AP_INVOICES_ALL",
        "component": "loader",
    }


async def test_similar_incidents_parses_kbs_answer() -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        assert request.url.path == SIMILAR_INCIDENTS_ROUTE.format(product_id=PRODUCT_ID)
        return httpx.Response(
            200,
            json=[
                {
                    "document_id": str(uuid.uuid4()),
                    "external_ref": "incident/INC-12",
                    "title": "BIP session dropped",
                    "url": None,
                    "score": 0.71,
                    "key_score": 0.9,
                    "vector_score": 0.6,
                    "reasons": ["same rule"],
                    "summary": "Re-queued; fixed on the next run.",
                    "resolution_type": "auto",
                    "verification_outcome": "verified",
                }
            ],
        )

    [incident] = await kb(answer).similar_incidents(PRODUCT_ID, rule_code="F03")
    assert (incident.ref, incident.source, incident.outcome) == (
        "incident/INC-12",
        KNOWLEDGE_BASE,
        "verified",
    )


# --- the catalog fallback ---------------------------------------------------------------------


def test_the_catalog_finds_a_fault_from_its_error_text() -> None:
    passages = CatalogSearch().search("RITESYNC", F03_TEXT)
    assert passages[0].ref == "F03"
    assert passages[0].source == CATALOG
    assert "Usual fix: Re-queue the table" in passages[0].content


def test_the_rule_the_line_matched_comes_first() -> None:
    [first, *_] = CatalogSearch().search(
        "RITESYNC", "The following tables have duplicates:", rule_code="F20"
    )
    assert (first.ref, first.score) == ("F20", 1.0)


@pytest.mark.parametrize(("code", "message"), DOCUMENT_ERRORS)
def test_each_document_error_finds_its_fault_first_without_kb(code: str, message: str) -> None:
    """With kb down, the agent still gets the right catalog entry and its workaround."""
    passages = CatalogSearch().search("RITESYNC", message)
    best = max(p.score or 0 for p in passages)
    assert code in [p.ref for p in passages if p.score == best]


def test_duplicates_bring_both_duplicate_faults_for_the_agent_to_choose() -> None:
    passages = CatalogSearch().search("RITESYNC", "The following tables have duplicates:")
    assert {p.ref for p in passages[:2]} == {"F20", "F21"}  # G18: the agent tells them apart


def test_unrelated_text_finds_nothing() -> None:
    assert CatalogSearch().search("RITESYNC", "quarterly sales dashboard colour scheme") == []


# --- the service: kb first, the catalog when kb can't answer -----------------------------------


async def test_kbs_passages_are_used_when_it_answers() -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"passages": [KB_PASSAGE], "stats": {}})

    knowledge = await service(kb(answer)).search_rules("RITESYNC", F03_TEXT)
    assert (knowledge.source, knowledge.note) == (KNOWLEDGE_BASE, None)
    assert [p.ref for p in knowledge.passages] == ["catalog/F03"]


async def test_a_slow_kb_falls_back_to_the_catalog_within_the_timeout() -> None:
    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200, json={"passages": []})

    started = asyncio.get_running_loop().time()
    knowledge = await service(kb(slow), timeout=0.2).search_rules("RITESYNC", F03_TEXT)
    assert asyncio.get_running_loop().time() - started < 1
    assert (knowledge.source, knowledge.note) == (CATALOG, KB_UNAVAILABLE)
    assert knowledge.passages[0].ref == "F03"


@pytest.mark.parametrize(
    "handler",
    [
        lambda request: httpx.Response(503, text="starting"),
        lambda request: httpx.Response(200, text="<html>proxy</html>"),
        lambda request: (_ for _ in ()).throw(httpx.ConnectError("refused", request=request)),
    ],
)
async def test_a_failing_kb_falls_back_to_the_catalog(handler: Any) -> None:
    knowledge = await service(kb(handler)).search_rules("RITESYNC", F03_TEXT)
    assert (knowledge.source, knowledge.note) == (CATALOG, KB_UNAVAILABLE)


async def test_nothing_relevant_in_kb_still_brings_the_catalog() -> None:
    def empty(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"passages": [], "insufficient_evidence": True})

    knowledge = await service(kb(empty)).search_rules("RITESYNC", F03_TEXT)
    assert (knowledge.source, knowledge.note) == (CATALOG, NOTHING_RELEVANT)


# --- against PostgreSQL -----------------------------------------------------------------------


async def test_past_incidents_come_from_postgres_even_when_kb_is_down(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    await raise_incident(session_factory, entity="STG_O2C_ORDERS")

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    svc = KnowledgeService(session_factory, client=kb(refuse), timeout_seconds=1)
    past = await svc.past_incidents("RITESYNC", rule_code="F01")
    assert past.note == KB_UNAVAILABLE
    # The pack's past fixes for the rule stand in for kb's (story 24), then Aegis's own.
    fixes = [i for i in past.incidents if i.source == CATALOG]
    assert fixes and all(i.seeded and i.ref.startswith("fix:seed-f01") for i in fixes)
    [incident] = [i for i in past.incidents if i.source == DATABASE]
    assert (incident.title, incident.reasons) == (
        "502 Bad Gateway on one table on STG_O2C_ORDERS",
        ["same rule F01"],
    )
    assert await svc.product_id("ritesync") is not None
    assert await svc.product_id("NOPRODUCT") is None
