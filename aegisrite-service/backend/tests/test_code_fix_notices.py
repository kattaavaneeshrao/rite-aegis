"""The code-fix messages added for the UX work: environment issue, a failure that ran out of
rounds, the 7-day watch closing (low priority) or the error coming back (high priority), the
tab each message's link opens, and the per-kind switches in the settings.

Teams goes through httpx's MockTransport; nothing leaves the machine. Database tests: skipped
without TEST_DATABASE_URL, run in CI.
"""

import json
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.notifications import message as msg
from app.notifications.message import NoticeEvent
from tests.test_notification_poller import (  # noqa: F401  (the fixtures)
    CONSOLE,
    Webhooks,
    add_event,
    deliveries,
    notifier,
    open_incident,
    save_map,
    teams_box,
    webhooks,
)

AT = datetime(2026, 11, 12, 9, 41, tzinfo=UTC)
ENV_ISSUE = {
    "summary": "The STG database refuses connections from the test runner",
    "suggested_fix": "Allow the runner address in the STG firewall",
    "evidence": "SECRET-EVIDENCE-DIFF --- a/x.py +++ b/x.py",
}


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
        "summary": "Extraction delay",
        "occurred_at": AT,
    }
    return NoticeEvent(**(fields | changes))


def cards(hooks: Webhooks) -> list[str]:
    return [json.dumps(p) for _h, p in hooks.posts]


async def kinds(factory: async_sessionmaker[AsyncSession]) -> list[str]:
    return sorted(r.kind for r in await deliveries(factory) if r.kind != "opened")


# --- the words and the links ---


def test_links_open_on_the_tab_of_the_kind() -> None:
    base = "https://aegis.example.com"
    assert msg.link_for(base, "7d4f", msg.CODE_FIX_REVIEW) == f"{base}/#/incident/7d4f?tab=fix"
    assert msg.link_for(base, "7d4f", msg.WATCH_CLOSED) == f"{base}/#/incident/7d4f?tab=timeline"
    assert msg.link_for(base, "7d4f", msg.OPENED) == f"{base}/#/incident/7d4f"
    assert msg.link_for(base, "7d4f") == f"{base}/#/incident/7d4f"
    assert msg.link_for("", "7d4f", msg.CODE_FIX_REVIEW) is None


def test_the_environment_issue_asks_to_confirm_resolved_in_aegis() -> None:
    event = notice(msg.ENVIRONMENT_ISSUE, reason="Pre QA found: x.")
    link = "https://aegis.example.com/#/incident/7d4f?tab=fix"
    card = msg.teams_payload(event, link)["attachments"][0]["content"]
    assert card["actions"][0]["title"] == "Confirm resolved in Aegis"
    assert f"Confirm resolved in Aegis: {link}" in msg.email_text(event, link)
    assert "Confirm resolved in Aegis" in msg.email_html(event, link)
    assert msg.headline(event).startswith("Environment issue found by Pre QA: ")


def test_the_pr_message_says_pr_ready_for_review_with_the_title() -> None:
    event = notice(msg.CODE_FIX_REVIEW, reason="CI is green on the pull request x.")
    assert msg.headline(event) == "PR ready for review: Loader stalled on STG_O2C_ORDERS"
    assert msg.WATCH_REOPENED in msg.KINDS and msg.ENVIRONMENT_ISSUE in msg.KINDS


def test_the_emails_carry_the_same_words_and_only_valid_recipients() -> None:
    event = notice(msg.WATCH_REOPENED, priority="HIGH", reason="The error came back: again.")
    email = msg.build_email(
        event,
        "https://aegis.example.com/#/incident/7d4f?tab=timeline",
        sender="aegis@example.com",
        recipients=msg.valid_recipients("a@example.com, not-an-address, b@example.com"),
    )
    assert email["To"] == "a@example.com, b@example.com"
    assert email["Subject"].startswith("[Aegis] The error came back: ")
    body = email.get_body(("plain",))
    assert body is not None and "?tab=timeline" in body.get_content()


# --- which events, to whom, what they say ---


async def test_an_environment_issue_says_what_was_found_and_the_suggested_fix(
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    webhooks: Webhooks,  # noqa: F811
) -> None:
    await save_map(session_factory, [teams_box()])
    incident_id = await open_incident(session_factory)
    await add_event(session_factory, incident_id, "CODE_FIX_ENVIRONMENT_ISSUE", ENV_ISSUE)
    await notifier(session_factory, webhooks).run_pass()
    issue = next(c for c in cards(webhooks) if "Environment issue found by Pre QA" in c)
    assert "The STG database refuses connections from the test runner" in issue
    assert "Suggested fix: Allow the runner address" in issue
    assert "confirm it in Aegis" in issue
    assert f"{CONSOLE}/#/incident/{incident_id}?tab=fix" in issue
    assert "Confirm resolved in Aegis" in issue
    assert "SECRET-EVIDENCE-DIFF" not in issue  # evidence and diffs are never in a message
    assert await kinds(session_factory) == ["environment_issue"]


async def test_rounds_exhausted_is_told_as_a_failed_code_fix_once(
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    webhooks: Webhooks,  # noqa: F811
) -> None:
    await save_map(session_factory, [teams_box()])
    incident_id = await open_incident(session_factory)
    await add_event(
        session_factory,
        incident_id,
        "PLANNING_ROUNDS_EXHAUSTED",
        {"round": 3, "reason": "Planning stopped after 3 rounds; people decide what next"},
    )
    await notifier(session_factory, webhooks).run_pass()
    await notifier(session_factory, webhooks).run_pass()  # dedup: the box is told once
    failed = [c for c in cards(webhooks) if "The code fix did not complete" in c]
    assert len(failed) == 1
    assert "Planning stopped after 3 rounds" in failed[0]
    assert f"{CONSOLE}/#/incident/{incident_id}?tab=fix" in failed[0]
    assert await kinds(session_factory) == ["code_fix_failed"]


async def test_a_reopened_or_flagged_watch_is_high_priority_whatever_the_boxs_minimum(
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    webhooks: Webhooks,  # noqa: F811
) -> None:
    await save_map(session_factory, [teams_box(min_priority="Critical")])
    incident_id = await open_incident(session_factory, priority="LOW")
    data = {"summary": "STG_O2C_ORDERS stalled again", "next_step": "A person approves a new fix"}
    await add_event(session_factory, incident_id, "OVERSIGHT_WATCH_REOPENED", data)
    await add_event(session_factory, incident_id, "OVERSIGHT_WATCH_FLAGGED", data)
    await notifier(session_factory, webhooks).run_pass()
    came_back = [c for c in cards(webhooks) if "The error came back" in c]
    assert len(came_back) == 2
    assert all('"HIGH - The error came back' in c for c in came_back)
    assert all("STG_O2C_ORDERS stalled again" in c for c in came_back)
    assert all(f"{CONSOLE}/#/incident/{incident_id}?tab=timeline" in c for c in came_back)
    assert await kinds(session_factory) == ["watch_reopened", "watch_reopened"]


async def test_a_closed_watch_is_low_priority_only_for_boxes_that_ask_for_low(
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    webhooks: Webhooks,  # noqa: F811
) -> None:
    await save_map(
        session_factory,
        [teams_box("teams-1", min_priority="Medium"), teams_box("teams-2", min_priority="Low")],
    )
    incident_id = await open_incident(session_factory, priority="LOW")
    await add_event(
        session_factory, incident_id, "OVERSIGHT_WATCH_CLOSED", {"checks": 14, "reason": "quiet"}
    )
    await notifier(session_factory, webhooks).run_pass()
    closed = [c for c in cards(webhooks) if "Watch closed" in c]
    assert len(closed) == 1 and '"LOW - Watch closed' in closed[0]
    assert "did not come back (14 checks)" in closed[0]
    rows = [r for r in await deliveries(session_factory) if r.kind == "watch_closed"]
    assert [r.box_id for r in rows] == ["teams-2"]


@pytest.mark.parametrize(
    ("setting", "event_type", "data"),
    [
        ("notify_code_fix_environment_issue", "CODE_FIX_ENVIRONMENT_ISSUE", ENV_ISSUE),
        ("notify_code_fix_failed", "PLANNING_ROUNDS_EXHAUSTED", {"round": 3, "reason": "x"}),
        ("notify_code_fix_failed", "CODE_FIX_FAILED", {"reason": "stage_failed"}),
        ("notify_watch_reopened", "OVERSIGHT_WATCH_REOPENED", {"summary": "again"}),
        ("notify_watch_closed", "OVERSIGHT_WATCH_CLOSED", {"checks": 3}),
        ("notify_code_fix_question", "CODE_FIX_QUESTION", {"question": "Which branch?"}),
        ("notify_code_fix_pr_ready", "CODE_FIX_READY", {"pr_url": "https://github.com/x/y/pull/1"}),
    ],
)
async def test_a_kind_switched_off_in_the_settings_is_not_sent(
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    webhooks: Webhooks,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    setting: str,
    event_type: str,
    data: dict[str, Any],
) -> None:
    monkeypatch.setattr(settings, setting, False)
    await save_map(session_factory, [teams_box(min_priority="Low")])
    incident_id = await open_incident(session_factory, priority="LOW")
    await add_event(session_factory, incident_id, event_type, data)
    await notifier(session_factory, webhooks).run_pass()
    assert await kinds(session_factory) == []

    monkeypatch.setattr(settings, setting, True)
    await notifier(session_factory, webhooks).run_pass()  # on again: the event is still fresh
    assert len(await kinds(session_factory)) == 1
