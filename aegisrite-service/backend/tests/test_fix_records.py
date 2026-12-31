"""Fix records and the verification endpoint (Aegis v2 B6), against PostgreSQL: the API's shapes,
404, 409 and permissions, approving into the knowledge base (and what happens when it is down),
rejecting, and the retry of a push.

The knowledge base is a stand-in (tests/fake_knowledge.py); the client itself is tested against
httpx's mock transport. Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import jwt
import pytest
from httpx import AsyncClient
from jsonschema import Draft202012Validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.knowledge.admin import KnowledgeAdmin, KnowledgeAdminError
from app.models.verification import FixRecord
from app.verify.service import MAX_KB_ATTEMPTS, retry_delay, retry_unpushed
from app.verify.types import DraftFixRequest
from tests.conftest import REPO_ROOT
from tests.fake_knowledge import FakeKnowledgeAdmin
from tests.fakes import run_activity
from tests.helpers import auth_headers
from tests.incident_helpers import audit_count, execute_sql, timeline_types
from tests.verify_helpers import activities, add_run, check, fix_answer, repeat, start, verifiable

pytestmark = pytest.mark.usefixtures("seeded_catalog")

CONTRACT_KEYS = {
    "id",
    "incident_id",
    "incident_ref",
    "product",
    "environment",
    "title",
    "root_cause",
    "resolution",
    "resolution_type",
    "verification_outcome",
    "actions",
    "drafted_by",
    "drafted_at",
    "status",
    "decided_by",
    "decided_at",
    "decision_reason",
    "kb_pushed",
}
# Added to the agreed shape: nothing the console was promised changes.
ADDITIVE_KEYS = {"evidence_summary", "drafted_note"}
REASON = "The cause and the fix read right"


async def draft_one(
    factory: async_sessionmaker[AsyncSession],
    *,
    answer: dict[str, Any] | None = None,
    **changes: Any,
) -> tuple[str, str]:
    """A verified, resolved incident with its fix record drafted. Returns the incident id and the
    record's id."""
    verify = activities(factory, answer or fix_answer())
    incident_id, run_id = await verifiable(factory, **changes)
    started = await start(verify, incident_id, run_id)
    assert (await check(verify, incident_id, started.verification_id)).state == "verified"
    await run_activity(
        verify.draft_fix_record,
        DraftFixRequest(incident_id=incident_id, verification_id=started.verification_id),
    )
    async with factory() as session:
        record = (
            await session.execute(
                select(FixRecord).where(FixRecord.incident_id == uuid.UUID(incident_id))
            )
        ).scalar_one()
    return incident_id, str(record.id)


# --- reading ---


async def test_a_fix_record_has_exactly_the_agreed_shape(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    incident_id, record_id = await draft_one(session_factory)
    headers = await auth_headers(db_client, "Operator")

    listed = (await db_client.get("/api/v1/fix-records", headers=headers)).json()["data"]
    one = (await db_client.get(f"/api/v1/fix-records/{record_id}", headers=headers)).json()["data"]
    assert [r["id"] for r in listed] == [record_id] and listed[0] == one
    assert set(one) == CONTRACT_KEYS | ADDITIVE_KEYS
    assert one["incident_id"] == incident_id
    assert one["incident_ref"].startswith("INC-F01-")
    assert (one["product"], one["environment"]) == ("RITESYNC", "LOCAL_STACK")
    assert one["resolution_type"] == "action" and one["verification_outcome"] == "verified"
    assert one["actions"] == ["A01 table=STG_O2C_ORDERS"]
    assert one["drafted_by"] == "verify" and one["status"] == "pending"
    assert (one["decided_by"], one["decided_at"], one["decision_reason"]) == (None, None, None)
    assert one["kb_pushed"] is False
    datetime.fromisoformat(one["drafted_at"])  # an ISO time


async def test_the_list_filters_by_product_and_status_and_pages(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    await draft_one(session_factory)
    second_incident, second = await draft_one(session_factory, entity="STG_O2C_LINES")
    await execute_sql(
        session_factory,
        "UPDATE fix_records SET status = 'rejected', decided_by = 'a@b.c', decided_at = now() "
        "WHERE id = CAST(:i AS uuid)",
        i=second,
    )
    headers = await auth_headers(db_client)
    url = "/api/v1/fix-records"

    async def ids(query: str) -> list[str]:
        return [r["id"] for r in (await db_client.get(url + query, headers=headers)).json()["data"]]

    assert len(await ids("")) == 2
    assert await ids("?status=rejected") == [second]
    assert len(await ids("?status=pending")) == 1
    assert len(await ids("?product=ritesync")) == 2
    assert await ids("?product=OTHER") == []
    assert len(await ids("?limit=1")) == 1
    assert len(await ids("?limit=1&offset=1")) == 1
    assert (await db_client.get(url + "?status=bogus", headers=headers)).status_code == 422
    assert second_incident


async def test_an_unknown_fix_record_is_a_404(db_client: AsyncClient) -> None:
    headers = await auth_headers(db_client)
    missing = await db_client.get(f"/api/v1/fix-records/{uuid.uuid4()}", headers=headers)
    assert (missing.status_code, missing.json()["error"]["code"]) == (404, "FIX_RECORD_NOT_FOUND")
    approve = await db_client.post(
        f"/api/v1/fix-records/{uuid.uuid4()}:approve", json={"reason": REASON}, headers=headers
    )
    assert (approve.status_code, approve.json()["error"]["code"]) == (404, "FIX_RECORD_NOT_FOUND")


async def test_reading_needs_a_signed_in_person(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    _, record_id = await draft_one(session_factory)
    for path in ("/api/v1/fix-records", f"/api/v1/fix-records/{record_id}"):
        response = await db_client.get(path)
        assert response.status_code == 401


# --- approving ---


async def test_approving_pushes_the_record_to_the_knowledge_base_as_a_fix(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    fake_kb: FakeKnowledgeAdmin,
) -> None:
    incident_id, record_id = await draft_one(session_factory)
    approver = "oncall@aegis.test"
    response = await db_client.post(
        f"/api/v1/fix-records/{record_id}:approve",
        json={"reason": REASON},
        headers=await auth_headers(db_client, "OnCall", email=approver),
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert set(data) == CONTRACT_KEYS | ADDITIVE_KEYS
    assert (data["status"], data["decided_by"], data["decision_reason"]) == (
        "approved",
        approver,
        REASON,
    )
    assert data["decided_at"] is not None and data["kb_pushed"] is True

    [pushed] = fake_kb.fixes
    assert pushed["fix_id"] == data["incident_ref"]
    assert pushed["resolution_type"] == "action" and pushed["verification_outcome"] == "verified"
    assert pushed["rule_id"] == "F01" and pushed["entity_id"] == "STG_O2C_ORDERS"
    assert "A01 table=STG_O2C_ORDERS" in pushed["resolution"]
    # What kb's own contract for a fix record accepts.
    schema = json.loads((REPO_ROOT / "schemas/knowledge/fix_record.schema.json").read_text())
    kb_fields = {k: v for k, v in pushed.items() if k != "product_id"}
    assert list(Draft202012Validator(schema).iter_errors(kb_fields)) == []

    assert "FIX_RECORD_APPROVED" in await timeline_types(session_factory, incident_id)
    assert await audit_count(session_factory, "FIX_RECORD_APPROVED") == 1


async def test_approving_while_the_knowledge_base_is_down_keeps_it_approved_to_push_later(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    fake_kb: FakeKnowledgeAdmin,
) -> None:
    _, record_id = await draft_one(session_factory)
    fake_kb.down = True
    response = await db_client.post(
        f"/api/v1/fix-records/{record_id}:approve",
        json={"reason": REASON},
        headers=await auth_headers(db_client, "Admin"),
    )
    data = response.json()["data"]
    assert (response.status_code, data["status"], data["kb_pushed"]) == (200, "approved", False)
    assert fake_kb.fixes == []
    async with session_factory() as session:
        row = (await session.execute(select(FixRecord))).scalar_one()
        assert row.kb_attempts == 1 and "can't be reached" in (row.kb_error or "")

    # Nothing is due at once: the retry waits its delay.
    assert await retry_unpushed(session_factory, knowledge=fake_kb) == {"tried": 0, "pushed": 0}
    # Once the delay has passed and the knowledge base is back, the next tick pushes it.
    fake_kb.down = False
    later = datetime.now(UTC) + retry_delay(1) + timedelta(seconds=1)
    assert await retry_unpushed(session_factory, knowledge=fake_kb, now=later) == {
        "tried": 1,
        "pushed": 1,
    }
    assert len(fake_kb.fixes) == 1
    listed = (
        await db_client.get("/api/v1/fix-records", headers=await auth_headers(db_client))
    ).json()["data"]
    assert listed[0]["kb_pushed"] is True
    # A pushed record is not pushed again.
    assert await retry_unpushed(session_factory, knowledge=fake_kb, now=later) == {
        "tried": 0,
        "pushed": 0,
    }
    async with session_factory() as session:
        row = (await session.execute(select(FixRecord))).scalar_one()
        assert row.kb_error is None and row.kb_pushed_at is not None


async def test_the_retry_delay_doubles_to_an_hour_and_stops_after_the_last_attempt(
    session_factory: async_sessionmaker[AsyncSession], fake_kb: FakeKnowledgeAdmin
) -> None:
    assert [retry_delay(n).total_seconds() for n in (1, 2, 3, 7, 8, 20)] == [
        60,
        120,
        240,
        3600,
        3600,
        3600,
    ]
    await draft_one(session_factory)
    await execute_sql(
        session_factory,
        "UPDATE fix_records SET status = 'approved', decided_by = 'a@b.c', decided_at = now(), "
        "kb_attempts = :n",
        n=MAX_KB_ATTEMPTS,
    )
    fake_kb.down = False
    far = datetime.now(UTC) + timedelta(days=2)
    assert await retry_unpushed(session_factory, knowledge=fake_kb, now=far) == {
        "tried": 0,
        "pushed": 0,
    }


# --- rejecting ---


async def test_rejecting_keeps_the_record_out_of_the_knowledge_base(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    fake_kb: FakeKnowledgeAdmin,
) -> None:
    incident_id, record_id = await draft_one(session_factory)
    response = await db_client.post(
        f"/api/v1/fix-records/{record_id}:reject",
        json={"reason": "The cause is wrong: it was the loader"},
        headers=await auth_headers(db_client, "Operator", email="ops@aegis.test"),
    )
    data = response.json()["data"]
    assert (response.status_code, data["status"], data["decided_by"]) == (
        200,
        "rejected",
        "ops@aegis.test",
    )
    assert data["decision_reason"] == "The cause is wrong: it was the loader"
    assert data["kb_pushed"] is False and fake_kb.fixes == []
    assert "FIX_RECORD_REJECTED" in await timeline_types(session_factory, incident_id)
    assert await audit_count(session_factory, "FIX_RECORD_REJECTED") == 1


@pytest.mark.parametrize(
    ("first", "second"), [("approve", "approve"), ("approve", "reject"), ("reject", "approve")]
)
async def test_a_second_decision_is_a_409(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    first: str,
    second: str,
) -> None:
    _, record_id = await draft_one(session_factory)
    headers = await auth_headers(db_client, "Admin")
    path = f"/api/v1/fix-records/{record_id}"
    assert (
        await db_client.post(f"{path}:{first}", json={"reason": REASON}, headers=headers)
    ).status_code == 200
    again = await db_client.post(f"{path}:{second}", json={"reason": REASON}, headers=headers)
    assert (again.status_code, again.json()["error"]["code"]) == (409, "ALREADY_DECIDED")
    assert again.json()["error"]["details"]["state"] == (
        "approved" if first == "approve" else "rejected"
    )


@pytest.mark.parametrize("reason", ["", "no", "   ", "x" * 501])
async def test_a_decision_needs_a_reason_of_three_to_five_hundred_characters(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], reason: str
) -> None:
    _, record_id = await draft_one(session_factory)
    headers = await auth_headers(db_client, "Admin")
    for verb in ("approve", "reject"):
        response = await db_client.post(
            f"/api/v1/fix-records/{record_id}:{verb}", json={"reason": reason}, headers=headers
        )
        assert response.status_code == 422
    still = await db_client.get(f"/api/v1/fix-records/{record_id}", headers=headers)
    assert still.json()["data"]["status"] == "pending"


async def test_a_reason_of_exactly_three_and_five_hundred_characters_is_taken(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    _, first = await draft_one(session_factory)
    _, second = await draft_one(session_factory, entity="STG_O2C_LINES")
    headers = await auth_headers(db_client, "Admin")
    for record_id, reason in ((first, "yes"), (second, "y" * 500)):
        response = await db_client.post(
            f"/api/v1/fix-records/{record_id}:reject", json={"reason": reason}, headers=headers
        )
        assert response.status_code == 200


# --- who may decide ---


async def test_deciding_needs_a_role_approval_roles_names(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, record_id = await draft_one(session_factory)
    monkeypatch.setattr(settings, "approval_roles", "Admin")
    path = f"/api/v1/fix-records/{record_id}"
    operator = await auth_headers(db_client, "Operator")
    for verb in ("approve", "reject"):
        denied = await db_client.post(f"{path}:{verb}", json={"reason": REASON}, headers=operator)
        assert (denied.status_code, denied.json()["error"]["code"]) == (
            403,
            "INSUFFICIENT_PERMISSIONS",
        )
    # Reading stays open to every signed-in person.
    assert (await db_client.get(path, headers=operator)).status_code == 200
    allowed = await db_client.post(
        f"{path}:approve", json={"reason": REASON}, headers=await auth_headers(db_client, "Admin")
    )
    assert allowed.status_code == 200


async def test_deciding_needs_a_recent_sign_in_as_approving_an_action_does(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    _, record_id = await draft_one(session_factory)
    stale = await auth_headers(db_client, "Admin", auth_time=datetime.now(UTC) - timedelta(hours=1))
    response = await db_client.post(
        f"/api/v1/fix-records/{record_id}:approve", json={"reason": REASON}, headers=stale
    )
    assert (response.status_code, response.json()["error"]["code"]) == (401, "STEP_UP_REQUIRED")
    unsigned = await db_client.post(
        f"/api/v1/fix-records/{record_id}:approve", json={"reason": REASON}
    )
    assert unsigned.status_code == 401


# --- the verification of an incident ---


async def test_the_verification_of_an_incident_has_the_agreed_shape(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    verify = activities(session_factory)
    incident_id, run_id = await verifiable(session_factory)
    headers = await auth_headers(db_client)
    url = f"/api/v1/incidents/{incident_id}/verification"
    missing = await db_client.get(url, headers=headers)
    assert (missing.status_code, missing.json()["error"]["code"]) == (404, "VERIFICATION_NOT_FOUND")

    started = await start(verify, incident_id, run_id)
    data = (await db_client.get(url, headers=headers)).json()["data"]
    assert set(data) == {
        "state",
        "attempt",
        "window_seconds",
        "started_at",
        "ends_at",
        "finished_at",
        "checks",
        "next",
    }
    assert (data["state"], data["attempt"], data["finished_at"], data["next"]) == (
        "checking",
        1,
        None,
        None,
    )
    assert data["window_seconds"] == settings.verify_window_seconds
    assert {c["status"] for c in data["checks"]} == {"pending"}
    assert set(data["checks"][0]) == {"name", "kind", "status", "detail"}

    await check(verify, incident_id, started.verification_id)
    done = (await db_client.get(url, headers=headers)).json()["data"]
    assert (done["state"], done["next"]) == ("verified", "resolved")
    assert done["finished_at"] is not None
    assert [(c["kind"], c["status"]) for c in done["checks"]] == [
        ("rule_quiet", "ok"),
        ("probe", "not_applicable"),
    ]


async def test_the_latest_attempt_is_the_one_shown_and_a_failure_says_what_follows(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    verify = activities(session_factory)
    incident_id, run_id = await verifiable(session_factory)
    headers = await auth_headers(db_client)
    url = f"/api/v1/incidents/{incident_id}/verification"
    first = await start(verify, incident_id, run_id)
    await repeat(session_factory, incident_id)
    await check(verify, incident_id, first.verification_id)
    failed = (await db_client.get(url, headers=headers)).json()["data"]
    assert (failed["state"], failed["attempt"], failed["next"]) == (
        "failed",
        1,
        "retry_diagnose",
    )
    assert [c["status"] for c in failed["checks"]][0] == "failed"

    second = await start(
        verify, incident_id, await add_run(session_factory, incident_id, attempt=2)
    )
    await repeat(session_factory, incident_id)
    assert (await db_client.get(url, headers=headers)).json()["data"]["attempt"] == 2
    await check(verify, incident_id, second.verification_id)
    gave_up = (await db_client.get(url, headers=headers)).json()["data"]
    assert (gave_up["state"], gave_up["attempt"], gave_up["next"]) == (
        "failed",
        2,
        "waiting_for_people",
    )


async def test_the_verification_of_an_unknown_incident_is_a_404(db_client: AsyncClient) -> None:
    missing = await db_client.get(
        f"/api/v1/incidents/{uuid.uuid4()}/verification", headers=await auth_headers(db_client)
    )
    assert (missing.status_code, missing.json()["error"]["code"]) == (404, "INCIDENT_NOT_FOUND")


async def test_an_incident_in_verifying_shows_that_status(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    incident_id, run_id = await verifiable(session_factory)
    await start(activities(session_factory), incident_id, run_id)
    headers = await auth_headers(db_client)
    one = (await db_client.get(f"/api/v1/incidents/{incident_id}", headers=headers)).json()["data"]
    assert one["status"] == "VERIFYING"
    listed = (await db_client.get("/api/v1/incidents", headers=headers)).json()["data"]
    assert [i["status"] for i in listed if i["id"] == incident_id] == ["VERIFYING"]
    # It is still open work: the "open" filter finds it.
    opened = (await db_client.get("/api/v1/incidents?state=open", headers=headers)).json()["data"]
    assert incident_id in [i["id"] for i in opened]


# --- the knowledge base client ---


PRODUCT_ID = uuid.uuid4()


def kb(handler: Any) -> KnowledgeAdmin:
    return KnowledgeAdmin(transport=httpx.MockTransport(handler))


async def test_a_fix_goes_to_kb_as_a_fix_record_with_a_write_token() -> None:
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        results = [{"external_ref": "fix:INC-1", "document_id": None, "outcome": "indexed"}]
        return httpx.Response(200, json={"source_id": str(uuid.uuid4()), "results": results})

    record = {"fix_id": "INC-1", "title": "t", "root_cause": "c", "resolution": "r"}
    await kb(answer).push_fix(PRODUCT_ID, record)

    [request] = seen
    assert request.url.path == f"/api/v1/products/{PRODUCT_ID}/knowledge/records"
    body = json.loads(request.content)
    assert (body["kind"], body["acl_groups"], body["records"]) == ("fix", ["aegis-ops"], [record])
    claims = jwt.decode(
        request.headers["authorization"].removeprefix("Bearer "),
        settings.kb_jwt_secret,
        algorithms=["HS256"],
        audience=settings.kb_jwt_audience,
    )
    assert claims["scopes"] == ["kb.read", "kb.write"] and claims["product_ids"] == [
        str(PRODUCT_ID)
    ]


@pytest.mark.parametrize(
    ("outcome", "reason"),
    [("rejected", "invalid FixRecord: root_cause"), ("failed", "embedding down"), ("dead", None)],
)
async def test_a_record_kb_answers_but_refuses_counts_as_not_pushed(
    outcome: str, reason: str | None
) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "source_id": str(uuid.uuid4()),
                "results": [{"external_ref": "fix:1", "outcome": outcome, "reason": reason}],
            },
        )

    with pytest.raises(KnowledgeAdminError, match="did not take the record"):
        await kb(answer).push_fix(PRODUCT_ID, {"fix_id": "1"})


async def test_an_unreachable_or_refusing_kb_raises() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")

    def refuses(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"error": {"message": "this token may not write"}})

    with pytest.raises(KnowledgeAdminError, match="can't be reached"):
        await kb(down).push_fix(PRODUCT_ID, {"fix_id": "1"})
    with pytest.raises(KnowledgeAdminError, match="may not write"):
        await kb(refuses).push_fix(PRODUCT_ID, {"fix_id": "1"})
