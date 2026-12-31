"""Suggested faults: a known fault drafted from an unknown fault that was fixed, for an Admin to
approve or reject before it becomes a rule.

The pattern drafting is tested on its own; the flow (fix record approved -> suggestion -> Admin
approves -> rule saved -> adopted) against PostgreSQL: skipped without TEST_DATABASE_URL.
"""

import re
import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.fault_suggestion import FaultSuggestion
from app.schemas.rule_detection import RuleDetection
from app.services.fault_suggestions import log_pattern, message_of
from tests.fake_knowledge import FakeKnowledgeAdmin
from tests.helpers import auth_headers
from tests.incident_helpers import audit_count, timeline_types
from tests.test_fix_records import draft_one

REASON = "The cause and the fix read right"
LINE = "Login failed for user 'svc_loader' on STG_O2C_ORDERS after 3 retries (1520 ms)"


# --- drafting the pattern -------------------------------------------------------------------


def test_the_pattern_keeps_the_words_and_lets_what_varies_vary() -> None:
    pattern = log_pattern(LINE, "STG_O2C_ORDERS")
    assert pattern is not None and pattern.startswith("(?i)")
    found = re.search(pattern, LINE)
    assert found is not None and found.group("entity_id") == "STG_O2C_ORDERS"
    other = "LOGIN FAILED for user 'etl' on STG_AP_INVOICES after 12 retries (88 ms)"
    again = re.search(pattern, other)
    assert again is not None and again.group("entity_id") == "STG_AP_INVOICES"
    assert re.search(pattern, "Connection reset by peer on STG_O2C_ORDERS") is None


def test_the_pattern_is_a_valid_detection_block() -> None:
    pattern = log_pattern(LINE, "STG_O2C_ORDERS")
    block = {
        "grouping_window_seconds": 900,
        "match": {"level": ["error"], "message_regex": pattern},
        "entity": "entity_id",
    }
    assert RuleDetection.model_validate(block).match.pattern is not None


def test_a_line_without_the_entity_still_gets_a_pattern() -> None:
    pattern = log_pattern("Loader stalled waiting for the lock after 30 s", "ritesync-loader")
    assert pattern is not None and "entity_id" not in pattern
    assert re.search(pattern, "Loader stalled waiting for the lock after 45 s")


def test_nothing_literal_left_gives_no_pattern() -> None:
    assert log_pattern("12 34 0x1f '5'", None) is None


def test_a_json_line_is_read_by_its_message() -> None:
    assert message_of('{"level": "error", "message": "Disk full on /data"}') == "Disk full on /data"
    assert message_of("plain text") == "plain text"


# --- the flow, against PostgreSQL ------------------------------------------------------------

pytestmark_db = pytest.mark.usefixtures("seeded_catalog")

UNKNOWN: dict[str, Any] = {
    "rule": "U01",
    "entity": "STG_O2C_ORDERS",
    "classification": "new_anomaly",
    "summary": "New error type on ritesync-loader: Login failed for user on STG_O2C_ORDERS",
    "diagnostic_pack": {
        "evidence": [
            {
                "time": "2026-11-23T10:00:00Z",
                "level": "error",
                "component": "ritesync-loader",
                "line": LINE,
            }
        ]
    },
}


async def _approve_record(client: AsyncClient, record_id: str) -> None:
    response = await client.post(
        f"/api/v1/fix-records/{record_id}:approve",
        json={"reason": REASON},
        headers=await auth_headers(client, "Admin"),
    )
    assert response.status_code == 200, response.text


@pytestmark_db
async def test_approving_an_unknown_faults_fix_record_drafts_a_known_fault(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    fake_kb: FakeKnowledgeAdmin,
) -> None:
    incident_id, record_id = await draft_one(session_factory, **UNKNOWN)
    await _approve_record(db_client, record_id)

    listed = await db_client.get(
        "/api/v1/fault-suggestions?product=RITESYNC&status=pending",
        headers=await auth_headers(db_client),
    )
    [one] = listed.json()["data"]
    assert one["incident_id"] == incident_id and one["source"] == "fix_record"
    assert re.fullmatch(r"F[0-9]{2,3}", one["code"])
    draft = one["draft"]
    assert draft["component"] == "ritesync-loader"
    assert draft["default_tier"] == "approve"
    assert draft["action_plan"] == [{"code": "A01", "parameters": {"table": "{entity}"}}]
    match = draft["detection"]["match"]
    assert match["level"] == ["error"] and match["component"] == ["ritesync-loader"]
    found = re.search(match["message_regex"], LINE)
    assert found is not None and found.group("entity_id") == "STG_O2C_ORDERS"
    assert one["sample_lines"] == [LINE]
    assert "FAULT_SUGGESTED" in await timeline_types(session_factory, incident_id)


@pytestmark_db
async def test_a_known_faults_fix_record_drafts_nothing(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    fake_kb: FakeKnowledgeAdmin,
) -> None:
    _, record_id = await draft_one(session_factory)
    await _approve_record(db_client, record_id)
    async with session_factory() as session:
        assert (await session.execute(select(FaultSuggestion))).first() is None


@pytestmark_db
async def test_an_admin_approves_saves_the_rule_and_it_is_adopted(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    fake_kb: FakeKnowledgeAdmin,
) -> None:
    incident_id, record_id = await draft_one(session_factory, **UNKNOWN)
    await _approve_record(db_client, record_id)
    admin = await auth_headers(db_client, "Admin")
    [one] = (await db_client.get("/api/v1/fault-suggestions", headers=admin)).json()["data"]

    # Saving before approving is refused.
    early = await db_client.post(
        f"/api/v1/fault-suggestions/{one['id']}:adopted",
        json={"rule_code": one["code"]},
        headers=admin,
    )
    assert (early.status_code, early.json()["error"]["code"]) == (409, "NOT_APPROVED")

    approved = await db_client.post(
        f"/api/v1/fault-suggestions/{one['id']}:approve", json={"reason": REASON}, headers=admin
    )
    assert approved.status_code == 200 and approved.json()["data"]["status"] == "approved"
    again = await db_client.post(
        f"/api/v1/fault-suggestions/{one['id']}:reject", json={"reason": REASON}, headers=admin
    )
    assert (again.status_code, again.json()["error"]["code"]) == (409, "ALREADY_DECIDED")

    # The console saves the filled-in form as a rule, then records it.
    saved = await db_client.put(
        f"/api/v1/products/RITESYNC/rules/{one['code']}",
        json={**one["draft"], "reason": "From a fixed unknown fault"},
        headers=admin,
    )
    assert saved.status_code == 200, saved.text
    adopted = await db_client.post(
        f"/api/v1/fault-suggestions/{one['id']}:adopted",
        json={"rule_code": one["code"]},
        headers=admin,
    )
    data = adopted.json()["data"]
    assert (data["status"], data["rule_code"]) == ("adopted", one["code"])
    assert "FAULT_SUGGESTION_ADOPTED" in await timeline_types(session_factory, incident_id)
    assert await audit_count(session_factory, "FAULT_SUGGESTION_APPROVED") == 1


@pytestmark_db
async def test_only_an_admin_decides(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    fake_kb: FakeKnowledgeAdmin,
) -> None:
    _, record_id = await draft_one(session_factory, **UNKNOWN)
    await _approve_record(db_client, record_id)
    [one] = (
        await db_client.get("/api/v1/fault-suggestions", headers=await auth_headers(db_client))
    ).json()["data"]
    refused = await db_client.post(
        f"/api/v1/fault-suggestions/{one['id']}:reject",
        json={"reason": REASON},
        headers=await auth_headers(db_client, "Operator"),
    )
    assert refused.status_code == 403
    missing = await db_client.post(
        f"/api/v1/fault-suggestions/{uuid.uuid4()}:reject",
        json={"reason": REASON},
        headers=await auth_headers(db_client, "Admin"),
    )
    assert (missing.status_code, missing.json()["error"]["code"]) == (
        404,
        "FAULT_SUGGESTION_NOT_FOUND",
    )


def test_an_apostrophe_inside_a_word_does_not_open_a_quoted_span() -> None:
    line = "Can't connect to host 'db-prod-01.internal' on port 5432"
    pattern = log_pattern(line, None)
    assert pattern is not None and r"connect\s+to\s+host" in pattern
    assert re.search(pattern, "Can't connect to host 'other-host' on port 6543") is not None
    assert re.search(pattern, "Can't resolve host 'x' on port 1") is None
