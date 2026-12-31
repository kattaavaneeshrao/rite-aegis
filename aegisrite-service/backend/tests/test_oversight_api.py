"""Oversight's API (Aegis v2 B7): the reviews list and filters, one review, agree and disagree
(once, with the ledger block), and the summary the console opens with. The shapes are the
console's contract (aegisrite-web src/api/types.ts: OversightReview and OversightSummary).

Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.models.audit import AuditBlock
from app.models.oversight import OversightQueue, OversightReview
from tests.helpers import auth_headers
from tests.incident_helpers import execute_sql
from tests.oversight_helpers import link_model, make_incident, pause_oversight

Factory = async_sessionmaker[AsyncSession]
BASE = "/api/v1/oversight"
# The fields of the console's OversightReview type, and the one the service adds.
CONSOLE_FIELDS = {
    "id",
    "reviewed_at",
    "product",
    "environment",
    "incident_id",
    "incident_ref",
    "agent",
    "decision_kind",
    "decision_summary",
    "audit_block_id",
    "verdict",
    "reason",
    "model",
    "human_verdict",
    "human_by",
    "human_at",
    "human_note",
}
SUMMARY_FIELDS = {
    "backlog",
    "reviewed_24h",
    "ok_24h",
    "concern_24h",
    "serious_24h",
    "unreviewed_serious",
    "cap_per_hour",
    "paused",
    "has_model",
}


async def add_review(factory: Factory, **changes: Any) -> OversightReview:
    fields: dict[str, Any] = {
        "id": uuid.uuid4(),
        "reviewed_at": datetime.now(UTC),
        "product": "RITESYNC",
        "environment": "LOCAL_STACK",
        "incident_id": None,
        "incident_ref": None,
        "agent": "detect",
        "decision_kind": "detection",
        "decision_table": "detection_decisions",
        "decision_id": str(uuid.uuid4()),
        "audit_block_id": None,
        "decision_summary": "Detect decided known fault (F01) on INV_SUPPLY",
        "verdict": "ok",
        "reason": "The lines match F01.",
        "checks": ["rule: ok"],
        "model": "stub",
    }
    review = OversightReview(**(fields | changes))
    async with factory() as session:
        session.add(review)
        await session.commit()
    return review


async def get_json(client: AsyncClient, path: str, headers: dict[str, str]) -> Any:
    resp = await client.get(path, headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


# --- Reading ---------------------------------------------------------------------------------


async def test_the_list_has_the_consoles_shape_newest_first_and_checks_beside_it(
    db_client: AsyncClient, session_factory: Factory
) -> None:
    now = datetime.now(UTC)
    old = await add_review(session_factory, reviewed_at=now - timedelta(hours=2))
    new = await add_review(
        session_factory, reviewed_at=now - timedelta(minutes=1), verdict="serious"
    )
    headers = await auth_headers(db_client, "CodeOwner")  # any signed-in person may read
    rows = await get_json(db_client, f"{BASE}/reviews", headers)
    assert [r["id"] for r in rows] == [str(new.id), str(old.id)]
    assert set(rows[0]) == CONSOLE_FIELDS | {"checks"}
    assert rows[0]["checks"] == ["rule: ok"] and rows[0]["human_verdict"] is None


async def test_the_list_filters_by_product_verdict_agent_incident_and_what_people_said(
    db_client: AsyncClient, session_factory: Factory, seeded_catalog: None
) -> None:
    incident = await make_incident(session_factory)
    now = datetime.now(UTC)
    a = await add_review(session_factory, verdict="serious", agent="planning", reviewed_at=now)
    b = await add_review(
        session_factory,
        verdict="concern",
        agent="detect",
        incident_id=incident.id,
        incident_ref=incident.incident_key,
        human_verdict="agreed",
        human_by="lead@rite.digital",
        human_at=now,
        reviewed_at=now - timedelta(minutes=1),
    )
    c = await add_review(
        session_factory,
        agent="person",
        human_verdict="disagreed",
        human_by="lead@rite.digital",
        human_at=now,
        human_note="Fine as it is",
        reviewed_at=now - timedelta(minutes=2),
    )
    d = await add_review(
        session_factory, product="OTHERAPP", reviewed_at=now - timedelta(minutes=3)
    )
    headers = await auth_headers(db_client, "Operator")

    async def ids(query: str) -> list[str]:
        return [r["id"] for r in await get_json(db_client, f"{BASE}/reviews?{query}", headers)]

    assert await ids("verdict=serious") == [str(a.id)]
    assert await ids("verdict=concern") == [str(b.id)]
    assert await ids("agent=person") == [str(c.id)]
    assert await ids(f"incident_id={incident.id}") == [str(b.id)]
    assert await ids("human=agreed") == [str(b.id)]
    assert await ids("human=disagreed") == [str(c.id)]
    assert await ids("human=none") == [str(a.id), str(d.id)]
    assert await ids("product=OTHERAPP") == [str(d.id)]
    assert await ids("product=RITESYNC&verdict=ok") == [str(c.id)]
    # Paging.
    assert await ids("limit=2") == [str(a.id), str(b.id)]
    assert await ids("limit=2&offset=2") == [str(c.id), str(d.id)]
    assert (await db_client.get(f"{BASE}/reviews?verdict=bad", headers=headers)).status_code == 422
    assert (await db_client.get(f"{BASE}/reviews?agent=coding", headers=headers)).status_code == 422
    assert (await db_client.get(f"{BASE}/reviews?limit=0", headers=headers)).status_code == 422


async def test_one_review_by_id_and_a_missing_one_is_404(
    db_client: AsyncClient, session_factory: Factory
) -> None:
    review = await add_review(session_factory)
    headers = await auth_headers(db_client, "OnCall")
    one = await get_json(db_client, f"{BASE}/reviews/{review.id}", headers)
    assert one["id"] == str(review.id) and one["reason"] == "The lines match F01."
    missing = await db_client.get(f"{BASE}/reviews/{uuid.uuid4()}", headers=headers)
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "REVIEW_NOT_FOUND"


async def test_it_needs_a_sign_in(db_client: AsyncClient) -> None:
    assert (await db_client.get(f"{BASE}/reviews")).status_code == 401
    assert (await db_client.get(f"{BASE}/summary")).status_code == 401


# --- Agree and disagree ----------------------------------------------------------------------


async def test_a_person_agrees_with_or_without_a_note_and_it_goes_in_the_ledger(
    db_client: AsyncClient, session_factory: Factory
) -> None:
    review = await add_review(session_factory, verdict="concern")
    headers = await auth_headers(db_client, "Operator", email="lead@rite.digital")

    resp = await db_client.post(f"{BASE}/reviews/{review.id}:agree", json={}, headers=headers)
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert set(data) == CONSOLE_FIELDS | {"checks"}
    assert data["human_verdict"] == "agreed" and data["human_by"] == "lead@rite.digital"
    assert data["human_note"] is None and data["human_at"]

    async with session_factory() as session:
        block = await session.scalar(
            select(AuditBlock).where(AuditBlock.event_type == "OVERSIGHT_REVIEW_AGREED")
        )
    assert block is not None
    assert block.target_type == "oversight_review" and block.target_id == str(review.id)
    assert block.actor == "lead@rite.digital" and block.payload["human_verdict"] == "agreed"


async def test_disagreeing_needs_a_note_of_3_to_500_characters(
    db_client: AsyncClient, session_factory: Factory
) -> None:
    review = await add_review(session_factory, verdict="serious")
    headers = await auth_headers(db_client, "OnCall", email="oncall@rite.digital")
    url = f"{BASE}/reviews/{review.id}:disagree"
    assert (await db_client.post(url, json={}, headers=headers)).status_code == 422
    assert (await db_client.post(url, json={"note": "no"}, headers=headers)).status_code == 422
    assert (await db_client.post(url, json={"note": "x" * 501}, headers=headers)).status_code == 422

    resp = await db_client.post(url, json={"note": "  The window was open  "}, headers=headers)
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["human_verdict"] == "disagreed" and data["human_note"] == "The window was open"
    async with session_factory() as session:
        block = await session.scalar(
            select(AuditBlock).where(AuditBlock.event_type == "OVERSIGHT_REVIEW_DISAGREED")
        )
    assert block is not None and block.reason == "The window was open"


async def test_a_review_is_marked_once_and_the_409_says_who_did(
    db_client: AsyncClient, session_factory: Factory
) -> None:
    review = await add_review(session_factory)
    first = await auth_headers(db_client, "Operator", email="carol.smith@example.com")
    second = await auth_headers(db_client, "OnCall", email="dan@example.com")
    ok = await db_client.post(f"{BASE}/reviews/{review.id}:agree", json={}, headers=first)
    assert ok.status_code == 200

    for action, body in (("agree", {}), ("disagree", {"note": "I do not think so"})):
        again = await db_client.post(
            f"{BASE}/reviews/{review.id}:{action}", json=body, headers=second
        )
        assert again.status_code == 409
        error = again.json()["error"]
        assert error["code"] == "ALREADY_MARKED"
        # The console's toast reads who from the details.
        assert error["details"]["human_by"] == "carol.smith@example.com"
        assert error["details"]["human_verdict"] == "agreed"
        assert "carol.smith@example.com" in error["message"]
    # The first mark stands.
    one = await get_json(db_client, f"{BASE}/reviews/{review.id}", second)
    assert one["human_verdict"] == "agreed" and one["human_by"] == "carol.smith@example.com"


async def test_marking_a_missing_review_is_404(db_client: AsyncClient) -> None:
    headers = await auth_headers(db_client, "Operator")
    missing = uuid.uuid4()
    resp = await db_client.post(f"{BASE}/reviews/{missing}:agree", json={}, headers=headers)
    assert resp.status_code == 404 and resp.json()["error"]["code"] == "REVIEW_NOT_FOUND"


async def test_who_may_mark_follows_the_approval_roles_and_admins_always_may(
    db_client: AsyncClient, session_factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "approval_roles", "OnCall")
    review = await add_review(session_factory)
    url = f"{BASE}/reviews/{review.id}:agree"
    operator = await auth_headers(db_client, "Operator")
    denied = await db_client.post(url, json={}, headers=operator)
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "INSUFFICIENT_PERMISSIONS"
    # Reading is still open to them.
    assert (await db_client.get(f"{BASE}/reviews/{review.id}", headers=operator)).status_code == 200

    admin = await auth_headers(db_client, "Admin")
    assert (await db_client.post(url, json={}, headers=admin)).status_code == 200
    other = await add_review(session_factory)
    oncall = await auth_headers(db_client, "OnCall")
    assert (
        await db_client.post(f"{BASE}/reviews/{other.id}:agree", json={}, headers=oncall)
    ).status_code == 200


# --- The summary -----------------------------------------------------------------------------


async def queue_row(factory: Factory, product: str = "RITESYNC") -> None:
    async with factory() as session:
        session.add(
            OversightQueue(
                decision_table="detection_decisions",
                decision_id=str(uuid.uuid4()),
                product=product,
                environment="LOCAL_STACK",
                incident_id=None,
                agent="detect",
                decision_kind="detection",
                decided_at=datetime.now(UTC),
                enqueued_at=datetime.now(UTC),
                detail={},
            )
        )
        await session.commit()


async def test_the_summary_counts_the_last_day_the_backlog_and_unread_serious_reviews(
    db_client: AsyncClient, session_factory: Factory
) -> None:
    now = datetime.now(UTC)
    day_ago = now - timedelta(hours=25)
    await add_review(session_factory, verdict="ok")
    await add_review(session_factory, verdict="ok")
    await add_review(session_factory, verdict="concern")
    await add_review(session_factory, verdict="serious")
    marked = await add_review(
        session_factory, verdict="serious", human_verdict="agreed", human_by="a@b.c", human_at=now
    )
    # Older than 24 hours: not in the day's counts, but a serious one nobody read still is open.
    await add_review(session_factory, verdict="ok", reviewed_at=day_ago)
    await add_review(session_factory, verdict="serious", reviewed_at=day_ago)
    await add_review(session_factory, verdict="serious", product="OTHERAPP")
    await queue_row(session_factory)
    await queue_row(session_factory)
    await queue_row(session_factory, "OTHERAPP")
    headers = await auth_headers(db_client, "Operator")

    everything = await get_json(db_client, f"{BASE}/summary", headers)
    assert set(everything) == SUMMARY_FIELDS
    assert everything | {} == {
        "backlog": 3,
        "reviewed_24h": 6,
        "ok_24h": 2,
        "concern_24h": 1,
        "serious_24h": 3,
        "unreviewed_serious": 3,
        "cap_per_hour": settings.oversight_reviews_per_hour,
        "paused": False,
        "has_model": False,
    }
    assert marked.human_verdict == "agreed"
    ritesync = await get_json(db_client, f"{BASE}/summary?product=RITESYNC", headers)
    assert ritesync["backlog"] == 2 and ritesync["reviewed_24h"] == 5
    assert ritesync["serious_24h"] == 2 and ritesync["unreviewed_serious"] == 2
    other = await get_json(db_client, f"{BASE}/summary?product=OTHERAPP", headers)
    assert (other["backlog"], other["reviewed_24h"], other["serious_24h"]) == (1, 1, 1)


async def test_the_summary_says_whether_oversight_is_paused_and_has_a_model(
    db_client: AsyncClient, session_factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "oversight_reviews_per_hour", 77)
    headers = await auth_headers(db_client, "Operator")
    start = await get_json(db_client, f"{BASE}/summary", headers)
    assert (start["paused"], start["has_model"], start["cap_per_hour"]) == (False, False, 77)

    await link_model(session_factory)
    assert (await get_json(db_client, f"{BASE}/summary", headers))["has_model"] is True

    # Paused in one environment is not paused: Oversight still watches the others.
    await pause_oversight(session_factory, "SUMMIT_PROD")
    assert (await get_json(db_client, f"{BASE}/summary", headers))["paused"] is False
    # Paused in every environment (the Governance switch for all of them).
    await execute_sql(
        session_factory,
        "INSERT INTO agent_controls (id, agent_id, product_id, environment_id, paused, "
        "forced_shadow, allow_list, limits, updated_by) SELECT gen_random_uuid(), a.id, NULL, "
        "NULL, true, false, '{}', '{}'::jsonb, 'tests' FROM agents a WHERE a.key = 'oversight'",
    )
    assert (await get_json(db_client, f"{BASE}/summary", headers))["paused"] is True
    assert (await get_json(db_client, f"{BASE}/summary?product=RITESYNC", headers))[
        "paused"
    ] is True
