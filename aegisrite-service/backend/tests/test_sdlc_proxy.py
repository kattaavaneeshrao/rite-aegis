"""The console's proxy routes for the Code tab (story S8).

Each route signs its call to the SDLC Service (a fake one here, behind httpx's mock transport; its
own verifier checks the token), keeps what it reads inside the incident's own work item, answers in
Aegis's envelope, and shows a service that is down as an error with a code.

Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.models.audit import AuditBlock
from app.models.incident_event import IncidentEvent
from app.sdlc.client import SdlcClient
from app.sdlc.jws import TokenError
from tests.helpers import auth_headers
from tests.incident_helpers import raise_incident, timeline_types
from tests.sdlc_s8_helpers import (  # noqa: F401  (the fixtures)
    WORK_ITEM_ID,
    FakeService,
    Seen,
    add_work_item,
    fake_service,
    service_client,
)

pytestmark = [pytest.mark.usefixtures("seeded_catalog", "service_client")]

Rows = async_sessionmaker[AsyncSession]
WI = f"/v1/work-items/{WORK_ITEM_ID}"
QUESTION_ID = str(uuid.uuid4())
SECRET = "Hunter2Secret!"
POST_BODIES: dict[str, dict[str, Any]] = {
    "code/answers": {"question_id": QUESTION_ID, "text": "An answer"},
    "code:cancel": {"reason": "Stop it"},
    "code:request-changes": {"text": "Please change it"},
}


def code_of(response: httpx.Response) -> str:
    return str(response.json()["error"]["code"])


async def incident(rows: Rows) -> str:
    incident_id, _ = await raise_incident(rows, entity=f"TBL_{uuid.uuid4().hex[:8].upper()}")
    return incident_id


async def code_fix_entries(rows: Rows, incident_id: str) -> list[str]:
    return [t for t in await timeline_types(rows, incident_id) if t.startswith("CODE_FIX_")]


async def stale_headers(client: AsyncClient) -> dict[str, str]:
    return await auth_headers(client, "Operator", auth_time=datetime.now(UTC) - timedelta(hours=2))


# --- 1. each route reaches the service with a valid signature and returns the envelope ---


async def test_summary_is_the_work_item_in_the_envelope(
    db_client: AsyncClient, session_factory: Rows
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id, status="PR_OPEN")
    headers = await auth_headers(db_client, "Operator")
    response = await db_client.get(f"/api/v1/incidents/{incident_id}/code", headers=headers)
    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["data"]["status"] == "PR_OPEN"
    assert body["data"]["work_item_id"] == WORK_ITEM_ID
    assert body["data"]["incident_id"] == incident_id
    assert body["data"]["max_rounds"] == 3


async def test_steps_from_the_service_are_signed_and_passed_through(
    db_client: AsyncClient, session_factory: Rows, fake_service: FakeService
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id)
    steps = [{"id": 7, "stage": "coding", "kind": "decision"}]
    fake_service.reply("GET", f"{WI}/steps", steps)
    headers = await auth_headers(db_client, "Operator")
    response = await db_client.get(
        f"/api/v1/incidents/{incident_id}/code/steps?after=6&limit=20", headers=headers
    )
    assert response.status_code == 200
    assert response.json() == {"success": True, "data": steps, "error": None}
    (seen,) = fake_service.seen
    assert seen.query == {"after": "6", "limit": "20"}
    claims = fake_service.claims(seen)
    assert (claims.iss, claims.aud) == ("aegis", "aegis-sdlc")


@pytest.mark.parametrize(
    ("route", "data"),
    [
        ("questions", [{"id": QUESTION_ID, "question": "Which table?"}]),
        ("diff", {"files": [{"path": "a.py", "patch": "@@"}]}),
    ],
)
async def test_reads_are_signed_and_unchanged(
    db_client: AsyncClient,
    session_factory: Rows,
    fake_service: FakeService,
    route: str,
    data: Any,
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id)
    fake_service.reply("GET", f"{WI}/{route}", data)
    headers = await auth_headers(db_client, "Operator")
    response = await db_client.get(f"/api/v1/incidents/{incident_id}/code/{route}", headers=headers)
    assert response.status_code == 200
    assert response.json() == {"success": True, "data": data, "error": None}
    (seen,) = fake_service.seen
    assert seen.body == b""
    fake_service.claims(seen)  # the verifier checks the hash of the empty body


async def test_findings_are_the_work_items_findings(
    db_client: AsyncClient, session_factory: Rows, fake_service: FakeService
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id)
    found = [{"source": "reviewer", "severity": "high"}]
    fake_service.reply("GET", WI, {"id": WORK_ITEM_ID, "findings": found})
    headers = await auth_headers(db_client, "Operator")
    url = f"/api/v1/incidents/{incident_id}/code/findings"
    response = await db_client.get(url, headers=headers)
    assert response.json()["data"] == found
    assert fake_service.claims(fake_service.seen[0]).iss == "aegis"
    # A work item without findings is an empty list.
    fake_service.reply("GET", WI, {"id": WORK_ITEM_ID})
    assert (await db_client.get(url, headers=headers)).json()["data"] == []


async def test_answer_is_signed_over_its_body_and_recorded(
    db_client: AsyncClient, session_factory: Rows, fake_service: FakeService
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(
        session_factory,
        incident_id,
        status="NEEDS_INFO",
        open_question={"id": QUESTION_ID, "question": "Which table?"},
    )
    fake_service.reply("POST", f"{WI}/answers", {"accepted": True}, status=202)
    headers = await auth_headers(db_client, "Operator", email="ana@aegis.test")
    text = f"STG_O2C_ORDERS, with password={SECRET}"
    response = await db_client.post(
        f"/api/v1/incidents/{incident_id}/code/answers",
        json={"question_id": QUESTION_ID, "text": text},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["open_question"] is None
    (seen,) = fake_service.seen
    claims = fake_service.claims(seen)  # checks the body hash against the bytes that were sent
    assert claims.aud == "aegis-sdlc"
    assert seen.json == {
        "question_id": QUESTION_ID,
        "answer": text,
        "answered_by": "ana@aegis.test",
    }
    # The timeline holds the words, redacted; the ledger a digest of them and not the words.
    assert await code_fix_entries(session_factory, incident_id) == ["CODE_FIX_ANSWERED"]
    async with session_factory() as session:
        event = (
            await session.execute(
                select(IncidentEvent).where(IncidentEvent.type == "CODE_FIX_ANSWERED")
            )
        ).scalar_one()
        assert SECRET not in str(event.data)
        block = (
            await session.execute(
                select(AuditBlock).where(AuditBlock.event_type == "CODE_FIX_ANSWERED")
            )
        ).scalar_one()
        assert block.actor == "ana@aegis.test"
        assert block.target_id == incident_id
        assert SECRET not in str(block.payload)
        assert "answer_digest" in block.payload


async def test_the_verifier_refuses_a_body_that_is_not_the_one_signed(
    db_client: AsyncClient, session_factory: Rows, fake_service: FakeService
) -> None:
    """The fake's check is a real one: it fails when the body is not the one signed."""
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id)
    fake_service.reply("POST", f"{WI}/cancel", {"accepted": True}, status=202)
    headers = await auth_headers(db_client, "Operator")
    await db_client.post(
        f"/api/v1/incidents/{incident_id}/code:cancel",
        json={"reason": "Not needed"},
        headers=headers,
    )
    seen = fake_service.seen[0]
    tampered = Seen(seen.method, seen.path, seen.query, seen.body + b" ", seen.authorization)
    with pytest.raises(TokenError) as raised:
        fake_service.claims(tampered)
    assert raised.value.code == "body_mismatch"


async def test_every_call_has_its_own_token(
    db_client: AsyncClient, session_factory: Rows, fake_service: FakeService
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id)
    fake_service.reply("GET", f"{WI}/questions", [])
    headers = await auth_headers(db_client, "Operator")
    for _ in range(2):
        await db_client.get(f"/api/v1/incidents/{incident_id}/code/questions", headers=headers)
    first, second = (fake_service.claims(s) for s in fake_service.seen)
    assert first.jti != second.jti


async def test_cancel_is_signed_and_recorded(
    db_client: AsyncClient, session_factory: Rows, fake_service: FakeService
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id)
    fake_service.reply("POST", f"{WI}/cancel", {"accepted": True}, status=202)
    headers = await auth_headers(db_client, "Operator", email="ana@aegis.test")
    response = await db_client.post(
        f"/api/v1/incidents/{incident_id}/code:cancel",
        json={"reason": "The incident was fixed by hand"},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    (seen,) = fake_service.seen
    fake_service.claims(seen)
    assert seen.json == {"by": "ana@aegis.test", "reason": "The incident was fixed by hand"}
    assert await code_fix_entries(session_factory, incident_id) == ["CODE_FIX_CANCEL_REQUESTED"]


async def test_request_changes_goes_to_the_service_on_a_done_item(
    db_client: AsyncClient, session_factory: Rows, fake_service: FakeService
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id, status="DONE")
    fake_service.reply("POST", f"{WI}/changes-requested", {"accepted": True}, status=202)
    headers = await auth_headers(db_client, "Operator", email="ana@aegis.test")
    comment = f"Also handle the empty batch, password={SECRET}"
    response = await db_client.post(
        f"/api/v1/incidents/{incident_id}/code:request-changes",
        json={"text": comment},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    (seen,) = fake_service.seen
    fake_service.claims(seen)
    assert seen.json == {"by": "ana@aegis.test", "comments": [comment]}
    assert await code_fix_entries(session_factory, incident_id) == ["CODE_FIX_CHANGES_REQUESTED"]
    async with session_factory() as session:
        block = (
            await session.execute(
                select(AuditBlock).where(AuditBlock.event_type == "CODE_FIX_CHANGES_REQUESTED")
            )
        ).scalar_one()
        assert SECRET not in str(block.payload)


async def test_request_changes_needs_a_done_item(
    db_client: AsyncClient, session_factory: Rows, fake_service: FakeService
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id, status="CODING")
    headers = await auth_headers(db_client, "Operator")
    response = await db_client.post(
        f"/api/v1/incidents/{incident_id}/code:request-changes",
        json={"text": "Please change it"},
        headers=headers,
    )
    assert response.status_code == 409 and code_of(response) == "NOT_DONE"
    assert fake_service.seen == []


async def test_a_finished_item_cannot_be_answered_or_cancelled(
    db_client: AsyncClient, session_factory: Rows, fake_service: FakeService
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id, status="RESOLVED")
    headers = await auth_headers(db_client, "Operator")
    for route in ("code/answers", "code:cancel"):
        response = await db_client.post(
            f"/api/v1/incidents/{incident_id}/{route}", json=POST_BODIES[route], headers=headers
        )
        assert (response.status_code, code_of(response)) == (409, "CODE_FIX_ENDED"), route
    assert fake_service.seen == []


# --- 2. who may answer or ask for changes; a stale sign-in ---


@pytest.mark.parametrize("route", sorted(POST_BODIES))
async def test_someone_who_is_not_an_approver_cannot_act(
    db_client: AsyncClient,
    session_factory: Rows,
    fake_service: FakeService,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
) -> None:
    monkeypatch.setattr(settings, "approval_roles", "Admin")
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id, status="DONE")
    headers = await auth_headers(db_client, "Operator")
    response = await db_client.post(
        f"/api/v1/incidents/{incident_id}/{route}", json=POST_BODIES[route], headers=headers
    )
    assert response.status_code == 403 and code_of(response) == "INSUFFICIENT_PERMISSIONS"
    assert fake_service.seen == []
    assert await code_fix_entries(session_factory, incident_id) == []


async def test_a_non_approver_can_still_read(
    db_client: AsyncClient,
    session_factory: Rows,
    fake_service: FakeService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "approval_roles", "Admin")
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id)
    fake_service.reply("GET", f"{WI}/questions", [])
    fake_service.reply("GET", f"{WI}/steps", [])
    headers = await auth_headers(db_client, "Operator")
    for route in ("", "/steps", "/questions"):
        url = f"/api/v1/incidents/{incident_id}/code{route}"
        response = await db_client.get(url, headers=headers)
        assert response.status_code == 200, route


async def test_nobody_signed_out_reads_or_acts(
    db_client: AsyncClient, session_factory: Rows, fake_service: FakeService
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id)
    assert (await db_client.get(f"/api/v1/incidents/{incident_id}/code")).status_code == 401
    url = f"/api/v1/incidents/{incident_id}/code:cancel"
    assert (await db_client.post(url, json={"reason": "No"})).status_code in (401, 403)
    assert fake_service.seen == []


@pytest.mark.parametrize("route", ["code/answers", "code:request-changes"])
async def test_a_stale_sign_in_is_refused_for_an_answer_and_a_request_for_changes(
    db_client: AsyncClient, session_factory: Rows, fake_service: FakeService, route: str
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id, status="DONE")
    response = await db_client.post(
        f"/api/v1/incidents/{incident_id}/{route}",
        json=POST_BODIES[route],
        headers=await stale_headers(db_client),
    )
    assert response.status_code == 401 and code_of(response) == "STEP_UP_REQUIRED"
    assert fake_service.seen == []


# --- 3. another incident's work item is never reached ---


async def test_an_incident_without_a_code_fix_is_404_on_every_route(
    db_client: AsyncClient, session_factory: Rows, fake_service: FakeService
) -> None:
    mine = await incident(session_factory)
    other = await incident(session_factory)
    await add_work_item(session_factory, other)
    headers = await auth_headers(db_client, "Operator")
    for route in ("", "/steps", "/questions", "/diff", "/findings"):
        response = await db_client.get(f"/api/v1/incidents/{mine}/code{route}", headers=headers)
        assert (response.status_code, code_of(response)) == (404, "CODE_FIX_NOT_FOUND"), route
    for route, body in POST_BODIES.items():
        response = await db_client.post(
            f"/api/v1/incidents/{mine}/{route}", json=body, headers=headers
        )
        assert (response.status_code, code_of(response)) == (404, "CODE_FIX_NOT_FOUND"), route
    assert fake_service.seen == []


async def test_an_unknown_incident_is_404(db_client: AsyncClient) -> None:
    headers = await auth_headers(db_client, "Operator")
    response = await db_client.get(f"/api/v1/incidents/{uuid.uuid4()}/code", headers=headers)
    assert response.status_code == 404


async def test_each_incident_reaches_only_its_own_work_item(
    db_client: AsyncClient, session_factory: Rows, fake_service: FakeService
) -> None:
    first, second = await incident(session_factory), await incident(session_factory)
    await add_work_item(session_factory, first, work_item_id="wi_first")
    await add_work_item(session_factory, second, work_item_id="wi_second")
    fake_service.reply("GET", "/v1/work-items/wi_first/questions", [{"id": "a"}])
    fake_service.reply("GET", "/v1/work-items/wi_second/questions", [{"id": "b"}])
    headers = await auth_headers(db_client, "Operator")
    one = await db_client.get(f"/api/v1/incidents/{first}/code/questions", headers=headers)
    two = await db_client.get(f"/api/v1/incidents/{second}/code/questions", headers=headers)
    assert one.json()["data"] == [{"id": "a"}] and two.json()["data"] == [{"id": "b"}]
    assert [s.path for s in fake_service.seen] == [
        "/v1/work-items/wi_first/questions",
        "/v1/work-items/wi_second/questions",
    ]


async def test_the_work_item_id_stays_one_path_segment(
    db_client: AsyncClient, session_factory: Rows, fake_service: FakeService
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id, work_item_id="wi/../other")
    headers = await auth_headers(db_client, "Operator")
    await db_client.get(f"/api/v1/incidents/{incident_id}/code/questions", headers=headers)
    assert fake_service.seen[0].raw_path.startswith("/v1/work-items/wi%2F..%2Fother/")


# --- 4. the service down, and what it refuses with ---


@pytest.mark.parametrize(
    "failure",
    [httpx.ConnectError("refused"), httpx.ReadTimeout("slow"), httpx.ConnectTimeout("slow")],
)
async def test_a_service_that_cannot_be_reached_is_502_with_a_code(
    db_client: AsyncClient, session_factory: Rows, fake_service: FakeService, failure: Exception
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id, status="NEEDS_INFO")
    fake_service.raises = failure
    headers = await auth_headers(db_client, "Operator")
    for route in ("steps", "questions", "diff", "findings"):
        url = f"/api/v1/incidents/{incident_id}/code/{route}"
        response = await db_client.get(url, headers=headers)
        assert (response.status_code, code_of(response)) == (502, "SDLC_UNAVAILABLE"), route
        assert response.json()["success"] is False
    for route in ("code/answers", "code:cancel"):
        response = await db_client.post(
            f"/api/v1/incidents/{incident_id}/{route}", json=POST_BODIES[route], headers=headers
        )
        assert (response.status_code, code_of(response)) == (502, "SDLC_UNAVAILABLE"), route
    # Nothing was recorded for what the service did not take.
    assert await code_fix_entries(session_factory, incident_id) == []


@pytest.mark.parametrize("status", [500, 502, 503, 504, 429, 408])
async def test_a_service_error_is_502_unavailable(
    db_client: AsyncClient, session_factory: Rows, fake_service: FakeService, status: int
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id)
    fake_service.reply("GET", f"{WI}/questions", status=status, code="internal")
    headers = await auth_headers(db_client, "Operator")
    url = f"/api/v1/incidents/{incident_id}/code/questions"
    response = await db_client.get(url, headers=headers)
    assert (response.status_code, code_of(response)) == (502, "SDLC_UNAVAILABLE")


async def test_a_service_that_answers_with_html_or_no_envelope_is_unavailable(
    db_client: AsyncClient, session_factory: Rows, fake_service: FakeService
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id)
    headers = await auth_headers(db_client, "Operator")
    fake_service.raw("GET", f"{WI}/questions", httpx.Response(200, text="<html>oops</html>"))
    one = await db_client.get(f"/api/v1/incidents/{incident_id}/code/questions", headers=headers)
    fake_service.raw("GET", f"{WI}/diff", httpx.Response(200, json=[1, 2]))
    two = await db_client.get(f"/api/v1/incidents/{incident_id}/code/diff", headers=headers)
    assert (one.status_code, code_of(one)) == (502, "SDLC_UNAVAILABLE")
    assert (two.status_code, code_of(two)) == (502, "SDLC_UNAVAILABLE")


async def test_a_service_that_is_not_configured_is_not_a_500(
    db_client: AsyncClient,
    session_factory: Rows,
    service_client: SdlcClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id)
    monkeypatch.setattr(service_client, "_base_url", "")
    headers = await auth_headers(db_client, "Operator")
    url = f"/api/v1/incidents/{incident_id}/code/questions"
    response = await db_client.get(url, headers=headers)
    assert (response.status_code, code_of(response)) == (502, "SDLC_UNAVAILABLE")


@pytest.mark.parametrize("status", [401, 403])
async def test_a_service_that_refuses_the_token_is_502_auth_failed(
    db_client: AsyncClient, session_factory: Rows, fake_service: FakeService, status: int
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id)
    fake_service.reply("GET", f"{WI}/diff", status=status, code="invalid_token")
    headers = await auth_headers(db_client, "Operator")
    response = await db_client.get(f"/api/v1/incidents/{incident_id}/code/diff", headers=headers)
    assert (response.status_code, code_of(response)) == (502, "SDLC_AUTH_FAILED")


async def test_a_service_404_is_code_fix_not_found(
    db_client: AsyncClient, session_factory: Rows
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id)  # the fake knows no such work item: 404
    headers = await auth_headers(db_client, "Operator")
    response = await db_client.get(f"/api/v1/incidents/{incident_id}/code/diff", headers=headers)
    assert (response.status_code, code_of(response)) == (404, "CODE_FIX_NOT_FOUND")


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (409, "no_open_question"),
        (409, "question_mismatch"),
        (409, "already_finished"),
        (422, "validation_failed"),
        (400, "bad_request"),
    ],
)
async def test_a_service_refusal_keeps_its_status_and_code(
    db_client: AsyncClient, session_factory: Rows, fake_service: FakeService, status: int, code: str
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id, status="NEEDS_INFO")
    fake_service.reply("POST", f"{WI}/answers", status=status, code=code)
    headers = await auth_headers(db_client, "Operator")
    response = await db_client.post(
        f"/api/v1/incidents/{incident_id}/code/answers",
        json=POST_BODIES["code/answers"],
        headers=headers,
    )
    assert (response.status_code, code_of(response)) == (status, code.upper())
    assert await code_fix_entries(session_factory, incident_id) == []


async def test_another_client_error_is_a_gateway_error_with_its_code(
    db_client: AsyncClient, session_factory: Rows, fake_service: FakeService
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id)
    fake_service.reply("POST", f"{WI}/cancel", status=413, code="too_big")
    headers = await auth_headers(db_client, "Operator")
    response = await db_client.post(
        f"/api/v1/incidents/{incident_id}/code:cancel", json={"reason": "Stop it"}, headers=headers
    )
    assert (response.status_code, code_of(response)) == (502, "TOO_BIG")


# --- no work item yet ---


async def test_an_item_the_service_has_not_got_yet(
    db_client: AsyncClient, session_factory: Rows, fake_service: FakeService
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id, status="SUBMITTING", work_item_id=None)
    headers = await auth_headers(db_client, "Operator")
    base = f"/api/v1/incidents/{incident_id}/code"
    summary = await db_client.get(base, headers=headers)
    assert summary.status_code == 200 and summary.json()["data"]["work_item_id"] is None
    for route in ("steps", "questions", "findings"):
        response = await db_client.get(f"{base}/{route}", headers=headers)
        assert response.status_code == 200 and response.json()["data"] == [], route
    diff = await db_client.get(f"{base}/diff", headers=headers)
    assert (diff.status_code, code_of(diff)) == (409, "CODE_FIX_NOT_SENT")
    answer = await db_client.post(
        f"{base}/answers", json=POST_BODIES["code/answers"], headers=headers
    )
    assert (answer.status_code, code_of(answer)) == (409, "CODE_FIX_NOT_SENT")
    assert fake_service.seen == []


# --- steps: stored `step` events, or the service's log ---


async def test_steps_default_to_the_stored_step_events(
    db_client: AsyncClient, session_factory: Rows, fake_service: FakeService
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id, steps=3)
    headers = await auth_headers(db_client, "Operator")
    url = f"/api/v1/incidents/{incident_id}/code/steps"
    steps = (await db_client.get(url, headers=headers)).json()["data"]
    assert [s["id"] for s in steps] == [1, 2, 3]
    assert [s["kind"] for s in steps] == ["tool_call", "decision", "tool_call"]
    assert steps[0]["stage"] == "coding" and steps[0]["rationale"] == "step 1"
    assert steps[0]["input"] == {"step": 1, "tool": "read_file"}
    assert steps[0]["output"] == {} and steps[0]["decision"] == "ok"
    paged = await db_client.get(f"{url}?after=1&limit=1", headers=headers)
    assert [s["id"] for s in paged.json()["data"]] == [2]
    assert fake_service.seen == []


async def test_stored_steps_are_served_while_the_service_is_down(
    db_client: AsyncClient, session_factory: Rows, fake_service: FakeService
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id, steps=1)
    fake_service.raises = httpx.ConnectError("refused")
    headers = await auth_headers(db_client, "Operator")
    response = await db_client.get(f"/api/v1/incidents/{incident_id}/code/steps", headers=headers)
    assert response.status_code == 200 and len(response.json()["data"]) == 1


async def test_source_service_asks_the_service_even_with_stored_steps(
    db_client: AsyncClient, session_factory: Rows, fake_service: FakeService
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id, steps=2)
    log = [{"id": 1, "stage": "coding", "kind": "decision", "hash": "abc"}]
    fake_service.reply("GET", f"{WI}/steps", log)
    headers = await auth_headers(db_client, "Operator")
    response = await db_client.get(
        f"/api/v1/incidents/{incident_id}/code/steps?source=service", headers=headers
    )
    assert response.json()["data"] == log
    assert len(fake_service.seen) == 1


async def test_source_events_never_asks_the_service(
    db_client: AsyncClient, session_factory: Rows, fake_service: FakeService
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id)  # no stored steps
    headers = await auth_headers(db_client, "Operator")
    response = await db_client.get(
        f"/api/v1/incidents/{incident_id}/code/steps?source=events", headers=headers
    )
    assert response.status_code == 200 and response.json()["data"] == []
    assert fake_service.seen == []


async def test_without_stored_steps_the_service_log_is_used(
    db_client: AsyncClient, session_factory: Rows, fake_service: FakeService
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id)
    fake_service.reply("GET", f"{WI}/steps", [{"id": 1}])
    headers = await auth_headers(db_client, "Operator")
    response = await db_client.get(f"/api/v1/incidents/{incident_id}/code/steps", headers=headers)
    assert response.json()["data"] == [{"id": 1}]


# --- input validation ---


@pytest.mark.parametrize("query", ["after=-1", "limit=0", "limit=501", "source=other", "after=x"])
async def test_steps_query_is_validated(
    db_client: AsyncClient, session_factory: Rows, query: str
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id)
    headers = await auth_headers(db_client, "Operator")
    url = f"/api/v1/incidents/{incident_id}/code/steps?{query}"
    assert (await db_client.get(url, headers=headers)).status_code == 422


@pytest.mark.parametrize(
    ("route", "body"),
    [
        ("code/answers", {"text": "An answer"}),
        ("code/answers", {"question_id": "not-a-uuid", "text": "An answer"}),
        ("code/answers", {"question_id": QUESTION_ID, "text": "   "}),
        ("code/answers", {"question_id": QUESTION_ID, "text": "x" * 8001}),
        ("code/answers", {"question_id": QUESTION_ID, "text": "ok", "extra": 1}),
        ("code:request-changes", {"text": "ab"}),
        ("code:request-changes", {"text": "x" * 4001}),
        ("code:request-changes", {"comments": ["Please change it"]}),
        ("code:request-changes", {"text": "Please change it", "extra": 1}),
        ("code:cancel", {"reason": ""}),
        ("code:cancel", {}),
    ],
)
async def test_bad_bodies_are_422_and_reach_nobody(
    db_client: AsyncClient,
    session_factory: Rows,
    fake_service: FakeService,
    route: str,
    body: dict[str, Any],
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id, status="DONE")
    headers = await auth_headers(db_client, "Operator")
    response = await db_client.post(
        f"/api/v1/incidents/{incident_id}/{route}", json=body, headers=headers
    )
    assert response.status_code == 422, response.text
    assert fake_service.seen == []


async def test_an_incident_id_that_is_not_a_uuid_is_422(db_client: AsyncClient) -> None:
    headers = await auth_headers(db_client, "Operator")
    response = await db_client.get("/api/v1/incidents/nope/code", headers=headers)
    assert response.status_code == 422
