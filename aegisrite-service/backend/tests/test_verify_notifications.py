"""Verify's notifications (Aegis v2 B6): which timeline events become `verify_failed` and
`fix_record_pending`, to whom (a box's minimum priority applies), and what the card and the email
say. Teams goes through httpx's MockTransport; nothing leaves the machine.

Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.notifications import message as msg
from app.notifications.message import NoticeEvent
from tests.test_notification_poller import (  # noqa: F401  (the fixtures)
    Webhooks,
    add_event,
    deliveries,
    notifier,
    open_incident,
    save_map,
    teams_box,
    webhooks,
)

AT = datetime(2026, 10, 30, 9, 41, tzinfo=UTC)
FAILED_CHECKS = [
    {
        "name": "Rule F01 stayed quiet on STG",
        "kind": "rule_quiet",
        "status": "failed",
        "detail": "The rule fired again on STG once after the action",
    },
    {"name": "Probe of API", "kind": "probe", "status": "ok", "detail": "API answers"},
]


def notice(kind: str, **changes: Any) -> NoticeEvent:
    fields: dict[str, Any] = {
        "event_id": "e1",
        "incident_id": "7d4f",
        "kind": kind,
        "product": "RITESYNC",
        "environment": "STALLION_PROD",
        "priority": "HIGH",
        "title": "Loader stalled on STG_O2C_ORDERS",
        "entity": "STG_O2C_ORDERS",
        "rule_id": "F01",
        "summary": "RiteSync extraction delay on stage table STG_O2C_ORDERS",
        "occurred_at": AT,
    }
    return NoticeEvent(**(fields | changes))


# --- the words ---


def test_the_new_kinds_are_known_with_their_headlines() -> None:
    assert msg.VERIFY_FAILED in msg.KINDS and msg.FIX_RECORD_PENDING in msg.KINDS
    failed = notice(msg.VERIFY_FAILED, reason="Aegis has sent it back. Failed: x.")
    pending = notice(msg.FIX_RECORD_PENDING, reason="Verify drafted a fix record: t.")
    assert msg.headline(failed) == "The fix did not work: Loader stalled on STG_O2C_ORDERS"
    assert msg.headline(pending).startswith("Fix record waiting for approval: Loader")
    # Like approvals they say Aegis, not the incident's priority, in the subject.
    assert msg.subject(failed).startswith("[Aegis] The fix did not work: ")
    assert msg.subject(pending).startswith("[Aegis] Fix record waiting for approval: ")


@pytest.mark.parametrize("kind", [msg.VERIFY_FAILED, msg.FIX_RECORD_PENDING])
def test_each_kind_has_a_card_and_both_emails_with_the_reason_and_the_link(kind: str) -> None:
    event = notice(kind, reason="Something a person should read")
    link = "https://aegis.example.com/#/incident/7d4f"
    card = msg.teams_payload(event, link)["attachments"][0]["content"]
    assert card["body"][0]["text"].startswith("HIGH - ")
    assert any(b.get("text") == "Something a person should read" for b in card["body"])
    assert card["actions"][0]["url"] == link
    assert "Something a person should read" in msg.email_text(event, link)
    assert "Something a person should read" in msg.email_html(event, link)


# --- which events, to which boxes ---


async def test_a_retry_and_a_give_up_are_told_as_the_fix_not_working(
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    webhooks: Webhooks,  # noqa: F811
) -> None:
    await save_map(session_factory, [teams_box()])
    incident_id = await open_incident(session_factory)
    await add_event(
        session_factory, incident_id, "VERIFY_RETRY", {"attempt": 1, "checks": FAILED_CHECKS}
    )
    await add_event(
        session_factory, incident_id, "VERIFY_GAVE_UP", {"attempt": 2, "checks": FAILED_CHECKS}
    )
    await notifier(session_factory, webhooks).run_pass()

    cards = [p["attachments"][0]["content"]["body"] for _, p in webhooks.posts]
    texts = {n: [b.get("text", "") for b in body] for n, body in enumerate(cards)}
    failed = [t for t in texts.values() if t[0].startswith("HIGH - The fix did not work")]
    assert len(failed) == 2
    retry, gave_up = failed
    assert "sent it back to Diagnose" in " ".join(retry)
    assert "The rule fired again on STG once after the action" in " ".join(retry)
    assert "A second attempt failed, so it needs people" in " ".join(gave_up)
    kinds = sorted(r.kind for r in await deliveries(session_factory) if r.kind != "opened")
    assert kinds == ["verify_failed", "verify_failed"]


async def test_a_drafted_fix_record_is_told_with_its_title(
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    webhooks: Webhooks,  # noqa: F811
) -> None:
    await save_map(session_factory, [teams_box()])
    incident_id = await open_incident(session_factory)
    await add_event(
        session_factory,
        incident_id,
        "FIX_RECORD_DRAFTED",
        {"fix_record_id": "r1", "title": "Extraction delay cleared by a restart"},
    )
    await notifier(session_factory, webhooks).run_pass()
    titles = webhooks.titles()
    assert any(t.startswith("HIGH - Fix record waiting for approval: ") for t in titles)
    body = [
        b["text"]
        for _, p in webhooks.posts
        for b in p["attachments"][0]["content"]["body"]
        if "Extraction delay cleared by a restart" in b.get("text", "")
    ]
    assert body and "Approve it to add it to the knowledge base" in body[0]
    assert "fix_record_pending" in [r.kind for r in await deliveries(session_factory)]


async def test_a_boxs_minimum_priority_applies_to_verify_messages(
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    webhooks: Webhooks,  # noqa: F811
) -> None:
    await save_map(
        session_factory,
        [teams_box("teams-1", min_priority="Critical"), teams_box("teams-2", min_priority="Low")],
    )
    incident_id = await open_incident(session_factory, priority="MEDIUM")
    await add_event(session_factory, incident_id, "VERIFY_GAVE_UP", {"checks": FAILED_CHECKS})
    await add_event(session_factory, incident_id, "FIX_RECORD_DRAFTED", {"title": "A fix"})
    await notifier(session_factory, webhooks).run_pass()
    # The Critical-only box hears nothing about a Medium incident; the Low box hears everything.
    assert webhooks.titles("hooks.example.com") == []
    kinds = [t.split(": ")[0] for t in webhooks.titles("other.example.com")]
    assert sorted(kinds) == [
        "MEDIUM - Fix record waiting for approval",
        "MEDIUM - Incident opened",
        "MEDIUM - The fix did not work",
    ]


async def test_the_other_verify_events_say_nothing(
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    webhooks: Webhooks,  # noqa: F811
) -> None:
    await save_map(session_factory, [teams_box()])
    incident_id = await open_incident(session_factory)
    for event in (
        "VERIFY_STARTED",
        "VERIFY_PASSED",
        "VERIFY_FAILED",
        "FIX_RECORD_APPROVED",
        "FIX_RECORD_REJECTED",
    ):
        await add_event(session_factory, incident_id, event, {})
    await notifier(session_factory, webhooks).run_pass()
    assert [r.kind for r in await deliveries(session_factory)] == ["opened"]


async def test_each_event_is_sent_once(
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    webhooks: Webhooks,  # noqa: F811
) -> None:
    await save_map(session_factory, [teams_box()])
    incident_id = await open_incident(session_factory)
    await add_event(session_factory, incident_id, "VERIFY_RETRY", {"checks": FAILED_CHECKS})
    n = notifier(session_factory, webhooks)
    await n.run_pass()
    await n.run_pass()
    assert len([t for t in webhooks.titles() if "The fix did not work" in t]) == 1
