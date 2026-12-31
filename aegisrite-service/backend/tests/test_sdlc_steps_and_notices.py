"""The Code tab's steps and the notices that follow the service's events (stories S7 and S8).

`GET /api/v1/incidents/{id}/code/steps` over `step` events stored through `POST
/api/v1/sdlc/events`, and the messages the notification poller sends after the events that need a
person (a question, a pull request ready for review) or say it did not work out (closed, failed,
refused), seen as the Teams card the box receives and as the delivery row.

Notices go to the environment's boxes, not to a mailbox of the approver: "the approver is
notified" means the message is of the code-fix kind and names the approver (by name, never by
address) where it asks them to act; the requester is never named.

Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

import json
from datetime import datetime
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.sdlc.client import work_item_path
from tests.helpers import auth_headers
from tests.sdlc_helpers import (  # noqa: F401  (the fixtures)
    gateways,
    jwks_source,
    sdlc,
    signing,
)
from tests.sdlc_s7_helpers import (  # noqa: F401  (the fixtures)
    APPROVER,
    REQUESTER,
    WORK_ITEM,
    Fix,
    Receiver,
    SignalLog,
    approved_fix,
    event_body,
    receiver,
    signals,
    ulid,
)
from tests.sdlc_s8_helpers import (  # noqa: F401  (the fixtures)
    FakeService,
    fake_service,
    service_client,
)
from tests.test_notification_people import add_person
from tests.test_notification_poller import (  # noqa: F401  (the fixtures)
    Webhooks,
    deliveries,
    notifier,
    save_map,
    teams_box,
    webhooks,
)

pytestmark = pytest.mark.usefixtures("seeded_catalog")
Factory = async_sessionmaker[AsyncSession]
APPROVER_NAME = "Alex Approver"
REQUESTER_NAME = "Olive Operator"


def step_data(n: int, *, tool: str | None = "read_file", **changes: Any) -> dict[str, Any]:
    return {
        "stage": "coder",
        "step": n,
        "tool": tool,
        "outcome": "ok",
        "summary": f"did thing {n}",
    } | changes


async def steps_of(client: AsyncClient, fix: Fix, query: str = "") -> list[dict[str, Any]]:
    headers = await auth_headers(client, "Operator")
    url = f"/api/v1/incidents/{fix.incident_id}/code/steps{query}"
    response = await client.get(url, headers=headers)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert isinstance(data, list)
    return data


# --- GET /incidents/{id}/code/steps over stored step events ---------------------------------


@pytest.mark.usefixtures("service_client")
async def test_steps_come_back_in_event_order_in_the_step_entry_shape(
    receiver: Receiver,  # noqa: F811
    session_factory: Factory,
    db_client: AsyncClient,
    fake_service: FakeService,  # noqa: F811
) -> None:
    fix = await approved_fix(session_factory, status="CODING")
    # delivered out of numeric order on purpose: the order is the event id's (a ULID: time)
    for n in (9, 2, 5):
        data = step_data(n, tool="read_file" if n != 5 else None)
        response = await receiver.send(fix, "step", n, data=data, round_=2)
        assert response.status_code == 204
    steps = await steps_of(db_client, fix)
    assert [s["input"]["step"] for s in steps] == [2, 5, 9]
    assert [s["id"] for s in steps] == [1, 2, 3]
    assert [s["kind"] for s in steps] == ["tool_call", "decision", "tool_call"]
    first = steps[0]
    assert first["stage"] == "coder" and first["round"] == 2
    assert first["input"] == {"step": 2, "tool": "read_file"}
    assert first["rationale"] == "did thing 2" and first["decision"] == "ok"
    assert first["output"] == {}
    assert datetime.fromisoformat(first["at"]).second == 2
    assert set(first) == {
        "id",
        "stage",
        "round",
        "kind",
        "input",
        "rationale",
        "decision",
        "output",
        "at",
    }
    assert fake_service.seen == []  # the default source with stored steps never asks the service


@pytest.mark.usefixtures("service_client")
async def test_only_applied_step_events_are_steps(
    receiver: Receiver,  # noqa: F811
    session_factory: Factory,
    db_client: AsyncClient,
) -> None:
    fix = await approved_fix(session_factory, status="CODING")
    await receiver.send(fix, "step", 1, data=step_data(1))
    await receiver.send(fix, "pr_opened", 2)  # not a step
    foreign = await receiver.send(fix, "step", 3, data=step_data(2), work_item_id="wi-other")
    assert foreign.status_code == 204  # stored as ignored, shown nowhere
    await receiver.send(fix, "step", 1, data=step_data(1))  # a duplicate
    await receiver.send(fix, "step", 4, data=step_data(3))
    assert [s["input"]["step"] for s in await steps_of(db_client, fix, "?source=events")] == [1, 3]
    outcomes = {e.event_id: e.outcome for e in await receiver.stored()}
    assert outcomes[ulid(3)] == "ignored"


@pytest.mark.usefixtures("service_client")
async def test_after_and_limit_page_through_the_stored_steps(
    receiver: Receiver,  # noqa: F811
    session_factory: Factory,
    db_client: AsyncClient,
) -> None:
    fix = await approved_fix(session_factory, status="CODING")
    for n in range(1, 6):
        await receiver.send(fix, "step", n, data=step_data(n))
    page = await steps_of(db_client, fix, "?after=1&limit=2")
    assert [(s["id"], s["input"]["step"]) for s in page] == [(2, 2), (3, 3)]
    assert await steps_of(db_client, fix, "?after=5") == []


@pytest.mark.usefixtures("service_client")
async def test_source_events_versus_source_service(
    receiver: Receiver,  # noqa: F811
    session_factory: Factory,
    db_client: AsyncClient,
    fake_service: FakeService,  # noqa: F811
) -> None:
    fix = await approved_fix(session_factory, status="CODING")
    log = [{"id": 1, "stage": "coding", "kind": "decision", "hash": "abc"}]
    fake_service.reply("GET", work_item_path(WORK_ITEM, "steps"), log)
    # no stored steps: the default falls back to the service's log, source=events does not
    assert await steps_of(db_client, fix) == log
    assert await steps_of(db_client, fix, "?source=events") == []
    assert len(fake_service.seen) == 1
    await receiver.send(fix, "step", 1, data=step_data(1))
    # with stored steps the default is the stored lines; source=service is always the log
    assert [s["rationale"] for s in await steps_of(db_client, fix)] == ["did thing 1"]
    assert await steps_of(db_client, fix, "?source=service") == log
    assert len(fake_service.seen) == 2


@pytest.mark.usefixtures("service_client")
async def test_steps_are_empty_until_the_service_has_the_work_item(
    session_factory: Factory,
    db_client: AsyncClient,
    fake_service: FakeService,  # noqa: F811
) -> None:
    fix = await approved_fix(session_factory, status="SUBMITTING", work_item_id=None)
    assert await steps_of(db_client, fix) == []
    assert fake_service.seen == []


# --- the notices ----------------------------------------------------------------------------

# event type, status it arrives in, the delivery kind it must produce (None: no notice)
NOTICES = [
    ("needs_info", "CODING", "code_fix_question"),
    ("done", "PR_OPEN", "code_fix_review"),
    ("closed", "PR_OPEN", "code_fix_failed"),
    ("failed", "CODING", "code_fix_failed"),
    ("rejected", "RECEIVED", "code_fix_failed"),
    ("merged", "DONE", None),
    ("pr_opened", "CODING", None),
    ("accepted", "RECEIVED", None),
    ("not_reproducible", "PRE_QA", None),
    ("environment_issue", "PRE_QA", None),
    ("deployed", "MERGED", None),
    ("post_qa_failed", "POST_QA", None),
    ("resolved", "POST_QA", None),
    ("rework", "PR_OPEN", None),
    ("step", "CODING", None),
]


async def code_fix_deliveries(session_factory: Factory) -> list[Any]:
    return [d for d in await deliveries(session_factory) if d.kind.startswith("code_fix")]


async def people_and_box(session_factory: Factory) -> None:
    await add_person(session_factory, APPROVER, APPROVER_NAME, ["Approver"])
    await add_person(session_factory, REQUESTER, REQUESTER_NAME)
    await save_map(session_factory, [teams_box(min_priority="Critical")])


@pytest.mark.parametrize(("type_", "before", "kind"), NOTICES)
async def test_each_event_notifies_with_its_kind_or_not_at_all(
    receiver: Receiver,  # noqa: F811
    session_factory: Factory,
    webhooks: Webhooks,  # noqa: F811
    type_: str,
    before: str,
    kind: str | None,
) -> None:
    await people_and_box(session_factory)
    fix = await approved_fix(session_factory, status=before)
    assert (await receiver.send(fix, type_, 1)).status_code == 204
    await notifier(session_factory, webhooks).run_pass()
    rows = await code_fix_deliveries(session_factory)
    assert [r.kind for r in rows] == ([kind] if kind else [])
    for row in rows:
        assert (row.status, row.channel, row.box_id) == ("sent", "teams", "teams-1")
        assert str(row.incident_id) == fix.incident_id
    shown = json.dumps(webhooks.posts)
    # nobody is named by address, and the requester is never named
    assert APPROVER not in shown and REQUESTER not in shown and REQUESTER_NAME not in shown
    # a second pass says nothing more
    await notifier(session_factory, webhooks).run_pass()
    assert len(await code_fix_deliveries(session_factory)) == len(rows)


async def test_the_question_and_the_review_name_the_approver_and_say_what_is_asked(
    receiver: Receiver,  # noqa: F811
    session_factory: Factory,
    webhooks: Webhooks,  # noqa: F811
) -> None:
    await people_and_box(session_factory)
    asking = await approved_fix(session_factory, status="CODING")
    ready = await approved_fix(
        session_factory, status="PR_OPEN", entity="STG_O2C_LINES", work_item_id="wi-0002"
    )
    await receiver.send(asking, "needs_info", 1)
    await receiver.send(ready, "done", 2, work_item_id="wi-0002")
    await notifier(session_factory, webhooks).run_pass()
    cards = [json.dumps(p) for _h, p in webhooks.posts]
    question = next(c for c in cards if "needs an answer" in c)
    review = next(c for c in cards if "ready for review" in c)
    assert f"Asking {APPROVER_NAME}: Which retry limit should the loader use?" in question
    assert f"{APPROVER_NAME}: review it in Aegis" in review
    assert "https://github.com/rite/ritesync/pull/42" in review


async def test_closed_and_failed_say_what_happened_and_that_planning_is_asked_again(
    receiver: Receiver,  # noqa: F811
    session_factory: Factory,
    webhooks: Webhooks,  # noqa: F811
) -> None:
    await people_and_box(session_factory)
    closed = await approved_fix(session_factory, status="PR_OPEN")
    failed = await approved_fix(
        session_factory, status="CODING", entity="STG_O2C_LINES", work_item_id="wi-0002"
    )
    await receiver.send(closed, "closed", 1)
    await receiver.send(failed, "failed", 2, work_item_id="wi-0002")
    await notifier(session_factory, webhooks).run_pass()
    shown = json.dumps(webhooks.posts)
    assert "was closed without merging. Planning is asked again." in shown
    assert "Ended: rounds_exhausted. Three rounds were not enough Planning is asked again." in shown
    assert {r.kind for r in await code_fix_deliveries(session_factory)} == {"code_fix_failed"}


async def test_a_cancelled_work_item_says_so_and_does_not_ask_planning(
    receiver: Receiver,  # noqa: F811
    session_factory: Factory,
    webhooks: Webhooks,  # noqa: F811
    signals: SignalLog,  # noqa: F811
) -> None:
    await people_and_box(session_factory)
    fix = await approved_fix(session_factory, status="CODING")
    data = {"reason": "cancelled", "detail": "Stopped by a person"}
    await receiver.send(fix, "failed", 1, data=data)
    await notifier(session_factory, webhooks).run_pass()
    assert "The code fix was cancelled. Stopped by a person" in json.dumps(webhooks.posts)
    assert signals.sent == []


async def test_a_duplicate_a_reminder_and_a_stale_copy_do_not_notify_again(
    receiver: Receiver,  # noqa: F811
    session_factory: Factory,
    webhooks: Webhooks,  # noqa: F811
) -> None:
    await people_and_box(session_factory)
    fix = await approved_fix(session_factory, status="CODING")
    await receiver.send(fix, "needs_info", 2)
    await receiver.send(fix, "needs_info", 2)  # a duplicate
    reminder = {**event_body(fix, "needs_info", 3)["data"], "reminder": True}
    await receiver.send(fix, "needs_info", 3, data=reminder)
    await receiver.send(fix, "needs_info", 1)  # older than the last applied: stale
    await notifier(session_factory, webhooks).run_pass()
    assert [r.kind for r in await code_fix_deliveries(session_factory)] == ["code_fix_question"]
