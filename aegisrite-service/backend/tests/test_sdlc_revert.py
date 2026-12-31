"""Revert PR: `POST /incidents/{id}/sdlc/revert` asks the SDLC Service to open a pull request that
reverts the merged fix, and the service's `revert_opened` event keeps its link.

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

from app.models.audit import AuditBlock
from app.models.sdlc import SdlcWorkItem
from app.sdlc.proxy import revert_of
from tests.helpers import auth_headers
from tests.incident_helpers import raise_incident, timeline_types
from tests.sdlc_helpers import (  # noqa: F401  (the fixtures)
    SdlcClient,
    gateways,
    jwks_source,
    sdlc,
    signing,
)
from tests.sdlc_s7_helpers import (  # noqa: F401  (the fixtures)
    Receiver,
    SignalLog,
    approved_fix,
    event_body,
    receiver,
    signals,
)
from tests.sdlc_s8_helpers import (  # noqa: F401  (the fixtures)
    WORK_ITEM_ID,
    FakeService,
    add_work_item,
    fake_service,
    service_client,
)

Rows = async_sessionmaker[AsyncSession]
WI = f"/v1/work-items/{WORK_ITEM_ID}"
REVERT_URL = "https://github.com/rite/ritesync/pull/57"
SECRET = "Hunter2Secret!"


def path_of(incident_id: str) -> str:
    return f"/api/v1/incidents/{incident_id}/sdlc/revert"


def code_of(response: httpx.Response) -> str:
    return str(response.json()["error"]["code"])


def reverted(**extra: Any) -> dict[str, Any]:
    """The service's answer: the work item, with `summary.revert` once the pull request is open."""
    return {
        "id": WORK_ITEM_ID,
        "status": "RESOLVED",
        "summary": {
            "revert": {
                "pr_url": REVERT_URL,
                "pr_number": 57,
                "by": "ana@aegis.test",
                "reason": "x",
                "opened_at": "2026-11-12T10:00:00+00:00",
            }
        },
        **extra,
    }


async def incident(rows: Rows) -> str:
    incident_id, _ = await raise_incident(rows, entity=f"TBL_{uuid.uuid4().hex[:8].upper()}")
    return incident_id


# --- the route ---


@pytest.mark.usefixtures("seeded_catalog", "service_client")
@pytest.mark.parametrize("status", ["MERGED", "DEPLOYING", "POST_QA", "RESOLVED", "FAILED"])
async def test_a_merged_fix_is_reverted_recorded_and_shown(
    db_client: AsyncClient, session_factory: Rows, fake_service: FakeService, status: str
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id, status=status)
    fake_service.reply("POST", f"{WI}/revert", reverted(), status=202)
    headers = await auth_headers(db_client, "Operator", email="ana@aegis.test")
    reason = f"Post QA failed on the fix, password={SECRET}"

    response = await db_client.post(path_of(incident_id), json={"reason": reason}, headers=headers)

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert (data["revert_pr_url"], data["revert_pr_number"]) == (REVERT_URL, 57)
    (seen,) = fake_service.seen
    fake_service.claims(seen)
    assert seen.json == {"by": "ana@aegis.test", "reason": reason}
    entries = [t for t in await timeline_types(session_factory, incident_id) if "REVERT" in t]
    assert entries == ["CODE_FIX_REVERT_REQUESTED"]
    async with session_factory() as session:
        block = (
            await session.execute(
                select(AuditBlock).where(AuditBlock.event_type == "CODE_FIX_REVERT_REQUESTED")
            )
        ).scalar_one()
    assert SECRET not in str(block.payload)
    again = await db_client.get(f"/api/v1/incidents/{incident_id}/code", headers=headers)
    assert again.json()["data"]["revert_pr_url"] == REVERT_URL


@pytest.mark.usefixtures("seeded_catalog", "service_client")
async def test_the_summary_has_no_revert_until_one_is_opened(
    db_client: AsyncClient, session_factory: Rows
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id, status="RESOLVED")
    headers = await auth_headers(db_client, "Operator")

    data = (await db_client.get(f"/api/v1/incidents/{incident_id}/code", headers=headers)).json()[
        "data"
    ]

    assert (data["revert_pr_url"], data["revert_pr_number"]) == (None, None)


@pytest.mark.usefixtures("seeded_catalog", "service_client")
@pytest.mark.parametrize(
    ("status_code", "code", "expected"),
    [
        (409, "not_merged", (409, "NOT_MERGED")),
        (409, "revert_already_opened", (409, "REVERT_ALREADY_OPENED")),
        (422, "revert_not_supported", (422, "REVERT_NOT_SUPPORTED")),
        (502, "code_host_error", (502, "SDLC_UNAVAILABLE")),
    ],
)
async def test_the_services_refusal_is_shown_and_nothing_is_recorded(
    db_client: AsyncClient,
    session_factory: Rows,
    fake_service: FakeService,
    status_code: int,
    code: str,
    expected: tuple[int, str],
) -> None:
    incident_id = await incident(session_factory)
    row_id = await add_work_item(session_factory, incident_id, status="DONE")
    fake_service.reply("POST", f"{WI}/revert", status=status_code, code=code)
    headers = await auth_headers(db_client, "Operator")

    response = await db_client.post(
        path_of(incident_id), json={"reason": "Revert it"}, headers=headers
    )

    assert (response.status_code, code_of(response)) == expected
    assert not [t for t in await timeline_types(session_factory, incident_id) if "REVERT" in t]
    async with session_factory() as session:
        item: Any = await session.get(SdlcWorkItem, row_id)
    assert item.revert_pr_url is None


@pytest.mark.usefixtures("seeded_catalog", "service_client")
async def test_an_incident_without_a_code_fix_is_404_and_one_not_yet_sent_is_409(
    db_client: AsyncClient, session_factory: Rows, fake_service: FakeService
) -> None:
    headers = await auth_headers(db_client, "Operator")
    none = await incident(session_factory)
    assert (
        await db_client.post(path_of(none), json={"reason": "Revert it"}, headers=headers)
    ).status_code == 404
    unsent = await incident(session_factory)
    await add_work_item(session_factory, unsent, status="SUBMITTING", work_item_id=None)

    response = await db_client.post(path_of(unsent), json={"reason": "Revert it"}, headers=headers)

    assert (response.status_code, code_of(response)) == (409, "CODE_FIX_NOT_SENT")
    assert fake_service.seen == []


@pytest.mark.usefixtures("seeded_catalog", "service_client")
async def test_who_may_revert(
    db_client: AsyncClient, session_factory: Rows, fake_service: FakeService
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id, status="RESOLVED")
    body = {"reason": "Revert it"}

    viewer = await db_client.post(
        path_of(incident_id), json=body, headers=await auth_headers(db_client, "Viewer")
    )
    stale = await db_client.post(
        path_of(incident_id),
        json=body,
        headers=await auth_headers(
            db_client, "Operator", auth_time=datetime.now(UTC) - timedelta(hours=2)
        ),
    )
    anonymous = await db_client.post(path_of(incident_id), json=body)

    assert viewer.status_code == 403
    assert stale.status_code in (401, 403)
    assert anonymous.status_code in (401, 403)
    assert fake_service.seen == []


@pytest.mark.usefixtures("seeded_catalog", "service_client")
async def test_a_reason_is_required(
    db_client: AsyncClient, session_factory: Rows, fake_service: FakeService
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id, status="RESOLVED")
    headers = await auth_headers(db_client, "Operator")

    for body in ({}, {"reason": ""}, {"reason": "ab"}):
        response = await db_client.post(path_of(incident_id), json=body, headers=headers)
        assert response.status_code == 422, body
    assert fake_service.seen == []


# --- the service's `revert_opened` event ---


@pytest.mark.usefixtures("seeded_catalog")
@pytest.mark.parametrize("status", ["MERGED", "RESOLVED", "FAILED"])
async def test_revert_opened_keeps_the_link_in_any_status_and_changes_nothing_else(
    receiver: Receiver,  # noqa: F811
    session_factory: Rows,
    signals: SignalLog,  # noqa: F811
    status: str,
) -> None:
    fix = await approved_fix(session_factory, status=status)
    data = {"pr_url": REVERT_URL, "pr_number": 57}

    response = await receiver.send(fix, "revert_opened", 1, data=data)

    assert response.status_code == 204
    item = await receiver.item(fix)
    assert (item.status, item.revert_pr_url, item.revert_pr_number) == (status, REVERT_URL, 57)
    (entry,) = await receiver.timeline(fix, "CODE_FIX_REVERT_OPENED")
    assert entry.data["pr_url"] == REVERT_URL and entry.data["pr_number"] == 57
    assert await receiver.ledger("CODE_FIX_REVERT_OPENED") == 1
    assert [e.outcome for e in await receiver.stored()] == ["applied"]
    assert signals.sent == []


@pytest.mark.usefixtures("seeded_catalog")
async def test_a_repeated_revert_opened_is_acknowledged_once(
    receiver: Receiver,  # noqa: F811
    session_factory: Rows,
) -> None:
    fix = await approved_fix(session_factory, status="RESOLVED")
    data = {"pr_url": REVERT_URL, "pr_number": 57}
    assert (await receiver.send(fix, "revert_opened", 1, data=data)).status_code == 204
    assert (await receiver.send(fix, "revert_opened", 1, data=data)).status_code == 204

    assert len(await receiver.timeline(fix, "CODE_FIX_REVERT_OPENED")) == 1


def test_the_revert_is_read_from_the_work_item_summary() -> None:
    assert revert_of(reverted()) == {"pr_url": REVERT_URL, "pr_number": 57}
    assert revert_of({"summary": {}}) == {}
    assert revert_of({"summary": {"revert": {"pr_url": "", "pr_number": True}}}) == {}
    assert revert_of(None) == {}
    assert revert_of({"summary": {"revert": {"pr_url": "x" * 5000}}})["pr_url"] == "x" * 2000
