"""GET /me/inbox: everything waiting on the signed-in person, by kind, with the roles and the
second-person rule respected, sorted by priority then age.

Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.incident import Incident
from app.models.sdlc import SdlcWatch, SdlcWorkItem
from app.schemas.inbox import INBOX_KINDS
from tests.helpers import auth_headers
from tests.incident_helpers import raise_incident
from tests.sdlc_s5_helpers import awaiting_code_fix
from tests.sdlc_s8_helpers import add_work_item
from tests.test_approve_and_run import awaiting_approval, make_executor

pytestmark = pytest.mark.usefixtures("seeded_catalog")

Factory = async_sessionmaker[AsyncSession]
ME = "oncall@aegis.test"  # `auth_headers(client, "OnCall")`


async def inbox(client: AsyncClient, role: str, email: str | None = None) -> dict[str, Any]:
    headers = await auth_headers(client, role, email=email)
    resp = await client.get("/api/v1/me/inbox", headers=headers)
    assert resp.status_code == 200, resp.text
    data: dict[str, Any] = resp.json()["data"]
    return data


async def set_incident(factory: Factory, incident_id: str, **values: Any) -> None:
    async with factory() as session:
        await session.execute(
            update(Incident).where(Incident.id == uuid.UUID(incident_id)).values(**values)
        )
        await session.commit()


async def set_item(factory: Factory, row_id: uuid.UUID, **values: Any) -> None:
    async with factory() as session:
        await session.execute(
            update(SdlcWorkItem).where(SdlcWorkItem.id == row_id).values(**values)
        )
        await session.commit()


def kinds_of(data: dict[str, Any]) -> list[str]:
    return [item["kind"] for item in data["items"]]


async def test_an_empty_inbox_says_so(db_client: AsyncClient) -> None:
    data = await inbox(db_client, "OnCall")
    assert data["total"] == 0 and data["items"] == []
    assert data["counts"] == dict.fromkeys(INBOX_KINDS, 0)


async def test_a_pending_approval_is_listed_but_not_for_who_raised_it(
    db_client: AsyncClient, session_factory: Factory
) -> None:
    incident_id, _ = await awaiting_approval(session_factory, make_executor(session_factory))

    data = await inbox(db_client, "OnCall")
    [item] = data["items"]
    assert (item["kind"], item["incident_id"], item["product"], item["environment"]) == (
        "approval",
        incident_id,
        "RITESYNC",
        "LOCAL_STACK",
    )
    assert item["action"]["type"] == "navigate"
    assert item["action"]["target"] == f"/incident/{incident_id}"
    assert data["counts"]["approval"] == 1 and data["total"] == 1

    # operator@aegis.test raised the incident: the second-person rule hides it from them
    assert (await inbox(db_client, "Operator"))["items"] == []


async def test_a_code_fix_awaits_a_person_who_did_not_cause_it(
    db_client: AsyncClient, session_factory: Factory
) -> None:
    incident_id = await awaiting_code_fix(session_factory)  # raised by operator, planned by planner

    [item] = (await inbox(db_client, "OnCall"))["items"]
    assert (item["kind"], item["incident_id"]) == ("code_fix_approval", incident_id)
    assert (await inbox(db_client, "Operator"))["items"] == []  # raised it
    assert (await inbox(db_client, "OnCall", email="planner@aegis.test"))["items"] == []


async def test_work_item_kinds_questions_environment_issues_and_pull_requests(
    db_client: AsyncClient, session_factory: Factory
) -> None:
    asked = (datetime.now(UTC) - timedelta(hours=3)).isoformat()
    question = {"id": "q1", "question": "Which schema is the loader on?", "asked_at": asked}
    first, _ = await raise_incident(session_factory, entity="TBL_ONE")
    await add_work_item(
        session_factory, first, status="NEEDS_INFO", open_question=question, work_item_id="wi_1"
    )
    second, _ = await raise_incident(session_factory, entity="TBL_TWO")
    await add_work_item(session_factory, second, status="ENVIRONMENT_ISSUE", work_item_id="wi_2")
    third, _ = await raise_incident(session_factory, entity="TBL_THREE")
    row = await add_work_item(session_factory, third, status="DONE", work_item_id="wi_3")
    await set_item(session_factory, row, mr_url="https://github.com/rite/ritesync/pull/42")

    data = await inbox(db_client, "OnCall")
    by_kind = {item["kind"]: item for item in data["items"]}
    assert set(by_kind) == {"question", "environment_issue", "pr_review"}
    assert by_kind["question"]["detail"] == "Which schema is the loader on?"
    assert by_kind["question"]["age_seconds"] >= 3 * 3600
    env = by_kind["environment_issue"]["action"]
    assert (env["label"], env["type"], env["method"]) == ("Confirm resolved", "api", "POST")
    assert env["target"] == f"/api/v1/incidents/{second}/sdlc/environment-resolved"
    assert env["confirm"]
    pr = by_kind["pr_review"]["action"]
    assert (pr["type"], pr["target"]) == ("external", "https://github.com/rite/ritesync/pull/42")
    assert data["counts"]["question"] == data["counts"]["pr_review"] == 1


async def test_work_items_of_an_owned_incident_go_to_its_owner_and_people_in_the_fix(
    db_client: AsyncClient, session_factory: Factory
) -> None:
    incident_id, _ = await raise_incident(session_factory)
    await add_work_item(session_factory, incident_id, status="ENVIRONMENT_ISSUE")
    await set_incident(session_factory, incident_id, owner="Dana", owner_contact="dana@aegis.test")

    assert (await inbox(db_client, "OnCall"))["items"] == []  # not the owner or in the fix
    assert kinds_of(await inbox(db_client, "OnCall", email="dana@aegis.test")) == [
        "environment_issue"
    ]
    # the approver of the code fix (helper: approver@aegis.test) is in the fix
    assert kinds_of(await inbox(db_client, "OnCall", email="approver@aegis.test")) == [
        "environment_issue"
    ]


async def test_an_incident_that_came_back_is_listed_once_with_no_new_fix_running(
    db_client: AsyncClient, session_factory: Factory
) -> None:
    incident_id, _ = await raise_incident(session_factory)
    row = await add_work_item(session_factory, incident_id, status="RESOLVED")
    now = datetime.now(UTC)
    async with session_factory() as session:
        session.add(
            SdlcWatch(
                incident_id=uuid.UUID(incident_id),
                sdlc_work_item_id=row,
                workflow_id="oversight-watch-x",
                status="flagged",
                started_at=now - timedelta(days=8),
                watch_until=now - timedelta(days=1),
                check_every_seconds=3600,
                earlier_reopens=1,
                ended_at=now - timedelta(days=1),
            )
        )
        await session.commit()

    [item] = (await inbox(db_client, "OnCall"))["items"]
    assert (item["kind"], item["action"]["label"]) == ("came_back", "Look into it")
    assert item["age_seconds"] >= 86400

    # a new fix running means it is being dealt with
    await add_work_item(session_factory, incident_id, status="CODING", work_item_id="wi_new")
    assert (await inbox(db_client, "OnCall"))["items"] == []


async def test_assigned_incidents_are_listed_unless_another_item_covers_them(
    db_client: AsyncClient, session_factory: Factory
) -> None:
    mine, _ = await raise_incident(session_factory, entity="TBL_MINE")
    await set_incident(session_factory, mine, owner="Me", owner_contact=ME.upper())
    covered = await awaiting_code_fix(session_factory, entity="TBL_COVERED")
    await set_incident(session_factory, covered, owner=ME)
    other, _ = await raise_incident(session_factory, entity="TBL_OTHER")
    await set_incident(session_factory, other, owner="x@aegis.test")

    data = await inbox(db_client, "OnCall")
    assert sorted(kinds_of(data)) == ["assigned", "code_fix_approval"]
    assigned = next(i for i in data["items"] if i["kind"] == "assigned")
    assert assigned["incident_id"] == mine


async def test_a_role_that_may_not_approve_sees_only_what_is_assigned_to_it(
    db_client: AsyncClient,
    session_factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.config import settings

    monkeypatch.setattr(settings, "approval_roles", "Admin")
    await awaiting_code_fix(session_factory, entity="TBL_FIX")
    mine, _ = await raise_incident(session_factory, entity="TBL_MINE")
    await set_incident(session_factory, mine, owner=ME)

    assert kinds_of(await inbox(db_client, "OnCall")) == ["assigned"]
    assert kinds_of(await inbox(db_client, "Admin")) == ["code_fix_approval"]


async def test_sorted_by_priority_then_oldest_first(
    db_client: AsyncClient, session_factory: Factory
) -> None:
    now = datetime.now(UTC)
    specs = [("LOW", 5), ("CRITICAL", 1), ("CRITICAL", 9), ("MEDIUM", 2)]
    ids = []
    for n, (priority, hours) in enumerate(specs):
        incident_id, _ = await raise_incident(session_factory, entity=f"TBL_{n}")
        await set_incident(
            session_factory,
            incident_id,
            owner=ME,
            priority=priority,
            first_seen_at=now - timedelta(hours=hours),
        )
        ids.append(incident_id)

    data = await inbox(db_client, "OnCall")
    assert [item["incident_id"] for item in data["items"]] == [ids[2], ids[1], ids[3], ids[0]]
    assert [item["priority"] for item in data["items"]] == ["CRITICAL", "CRITICAL", "MEDIUM", "LOW"]


async def test_the_inbox_needs_a_signed_in_person(db_client: AsyncClient) -> None:
    resp = await db_client.get("/api/v1/me/inbox")
    assert resp.status_code == 401
