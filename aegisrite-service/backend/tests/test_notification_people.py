"""People in notifications (Aegis v2 refinement): a person is shown by the name in the people
table, else by role, else as "a person" -- never by an email address and never by the
"[REDACTED:EMAIL]" token (the test run's `oversight_serious` mail read "[REDACTED:EMAIL] closed
the incident"). Covers every kind of message, the review's own words, and the review's summary.

Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.models import stand_in
from app.ai.providers import ProviderRequest
from app.models.oversight import OversightReview
from app.models.person import Person
from app.notifications import message as msg
from app.notifications.message import NoticeEvent
from app.notifications.poller import in_names
from app.oversight.review import REVIEW_TASK
from app.services.people_names import Named, scrub_text
from tests.fakes import run_activity
from tests.oversight_helpers import (
    add_action,
    add_approval,
    link_model,
    make_incident,
    minutes_ago,
    reviewer,
    reviews,
)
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

Factory = async_sessionmaker[AsyncSession]
DANA = "dana.lead@rite.digital"
NOBODY = "stranger@elsewhere.example"


async def add_person(
    factory: Factory, email: str, name: str, roles: list[str] | None = None
) -> None:
    now = datetime.now(UTC)
    async with factory() as session:
        session.add(
            Person(
                id=uuid.uuid4(),
                email=email,
                name=name,
                roles=roles or ["Operator"],
                password_hash=None,
                active=True,
                created_by="tests",
                created_at=now,
                updated_by="tests",
                updated_at=now,
            )
        )
        await session.commit()


# --- The words -------------------------------------------------------------------------------


def test_an_address_is_a_name_a_role_or_a_person_and_a_token_is_plain_words() -> None:
    known = {
        DANA: Named("Dana Lead", ("Operator",)),
        "ops@rite.digital": Named("", ("OnCall",)),
        "x@rite.digital": Named(" ", ()),
    }
    text = (
        f"{DANA} closed it; [REDACTED:EMAIL] agreed, ops@rite.digital and {NOBODY} saw it, "
        "x@rite.digital too; card [REDACTED:CARD] and [REDACTED]"
    )
    said = scrub_text(text, known)
    assert said == (
        "Dana Lead closed it; a person agreed, the on-call engineer and a person saw it, "
        "a person too; card (hidden) and (hidden)"
    )


def test_a_name_of_a_system_actor_stays_and_a_missing_one_is_a_person() -> None:
    from app.services.people_names import label_of

    assert label_of({}, "aegis") == "aegis"
    assert label_of({}, None) == "a person" and label_of({}, "") == "a person"
    assert label_of({}, NOBODY) == "a person"


# --- Every kind of message -------------------------------------------------------------------


def notice(kind: str, text: str) -> NoticeEvent:
    return NoticeEvent(
        event_id="e1",
        incident_id="7d4f",
        kind=kind,
        product="RITESYNC",
        environment="LOCAL_STACK",
        priority="HIGH",
        title=f"[REDACTED:EMAIL] closed it: {text}",
        entity="STG_O2C_ORDERS",
        rule_id="F01",
        summary=f"Summary from {DANA}",
        occurred_at=datetime(2026, 10, 31, 9, 0, tzinfo=UTC),
        asked=(f"A01: ask {NOBODY} first",),
        reason=f"Because {DANA} said so, and [REDACTED:EMAIL] too",
    )


@pytest.mark.parametrize("kind", msg.KINDS)
async def test_every_kind_of_message_shows_people_by_name_in_the_card_and_the_mail(
    session_factory: Factory, kind: str
) -> None:
    await add_person(session_factory, DANA, "Dana Lead")
    async with session_factory() as session:
        named = await in_names(session, notice(kind, "ok"))

    link = "https://aegis.example.com/#/incident/7d4f"
    card = json.dumps(msg.teams_payload(named, link))
    mail = msg.email_text(named, link) + msg.email_html(named, link) + msg.subject(named)
    for shown in (card, mail):
        assert "@" not in shown.replace("aegis.example.com", "") and "REDACTED" not in shown
        assert "Dana Lead" in shown and "a person" in shown
    assert named.reason == "Because Dana Lead said so, and a person too"
    assert named.asked == ("A01: ask a person first",)
    assert named.reason is not None


async def test_a_notice_without_a_reason_keeps_none(session_factory: Factory) -> None:
    async with session_factory() as session:
        named = await in_names(session, notice(msg.OPENED, "x"))
        bare = await in_names(session, NoticeEvent(**{**named.__dict__, "reason": None}))
    assert bare.reason is None


# --- Through the poller ----------------------------------------------------------------------


async def test_every_kind_the_poller_sends_names_people_and_never_the_token(
    session_factory: Factory,
    seeded_catalog: None,
    webhooks: Webhooks,  # noqa: F811
) -> None:
    await add_person(session_factory, DANA, "Dana Lead")
    await save_map(session_factory, [teams_box(min_priority="Low")])
    incident_id = await open_incident(session_factory, priority="HIGH")
    approval = {
        "approval_id": str(uuid.uuid4()),
        "action_code": "A01",
        "plan": [{"code": "A01", "preview": f"Restart, as {DANA} asked"}],
    }
    await add_event(session_factory, incident_id, "APPROVAL_REQUESTED", approval)
    await add_event(session_factory, incident_id, "APPROVAL_ESCALATED", approval)
    await add_event(
        session_factory,
        incident_id,
        "APPROVAL_EXPIRED",
        {**approval, "reason": f"{DANA} did not decide in time"},
    )
    await add_event(
        session_factory,
        incident_id,
        "CODE_CHANGE_NEEDED",
        {"code_change": f"Ask {NOBODY} to fix the query"},
    )
    await add_event(
        session_factory,
        incident_id,
        "VERIFY_RETRY",
        {"checks": [{"status": "failed", "detail": f"{DANA}'s probe still fails"}]},
    )
    await add_event(
        session_factory,
        incident_id,
        "FIX_RECORD_DRAFTED",
        {"title": f"Fix for {DANA}'s loader"},
    )
    await notifier(session_factory, webhooks).run_pass()
    # The close is told once the opening has been (the second pass).
    await add_event(
        session_factory,
        incident_id,
        "CLOSED",
        {"close_reason": "closed_by_user", "reason": f"Closed by {DANA}: [REDACTED:EMAIL] agreed"},
    )
    await notifier(session_factory, webhooks).run_pass()

    sent = {d.kind for d in await deliveries(session_factory)}
    assert sent == {
        "opened",
        "approval_requested",
        "approval_escalated",
        "approval_expired",
        "code_fix_needed",
        "verify_failed",
        "fix_record_pending",
        "closed",
    }
    for _host, payload in webhooks.posts:
        shown = json.dumps(payload).replace("aegis.example.com", "")
        assert "@" not in shown and "REDACTED" not in shown, shown
    text = json.dumps([p for _h, p in webhooks.posts])
    assert "Dana Lead" in text and "a person" in text


async def test_a_serious_review_reads_as_a_person_closed_it_not_as_a_token(
    session_factory: Factory,
    webhooks: Webhooks,  # noqa: F811
) -> None:
    """The case from the test run: the stored summary and reason carry the token."""
    await save_map(session_factory, [teams_box(min_priority="Critical")])
    async with session_factory() as session:
        session.add(
            OversightReview(
                id=uuid.uuid4(),
                reviewed_at=datetime.now(UTC) - timedelta(minutes=1),
                product="RITESYNC",
                environment="LOCAL_STACK",
                incident_id=None,
                agent="person",
                decision_kind="other",
                decision_table="incident_events",
                decision_id=str(uuid.uuid4()),
                decision_summary="[REDACTED:EMAIL] closed the incident: clear the way",
                verdict="serious",
                reason="Closed by [REDACTED:EMAIL] while the fault remains.",
                checks=["who: ok"],
            )
        )
        await session.commit()

    await notifier(session_factory, webhooks).run_pass()
    (title,) = webhooks.titles()
    assert title == (
        "HIGH - Oversight flagged a serious problem: a person closed the incident: clear the way"
    )
    card = json.dumps(webhooks.posts[0][1])
    assert "REDACTED" not in card and "person's other" not in card
    assert "Oversight's review of a person's decision: serious" in card
    assert "Closed by a person while the fault remains." in card


# --- The review's own words and summary ------------------------------------------------------


def answer(reason: str) -> Any:
    def respond(request: ProviderRequest) -> dict[str, Any]:
        return {
            "verdict": "concern",
            "reason": reason,
            "checks": [f"separation: problem, {reason[:40]}"],
        }

    return stand_in({REVIEW_TASK: respond})


async def test_a_review_that_says_person_a_and_b_is_stored_with_their_names(
    session_factory: Factory, seeded_catalog: None
) -> None:
    await add_person(session_factory, "lead@rite.digital", "Lee Lead", ["Admin"])
    await add_person(session_factory, "oncall@rite.digital", "Oli Oncall", ["OnCall"])
    incident = await make_incident(session_factory)
    plan = await add_action(session_factory, incident, at=minutes_ago(20))
    await add_approval(session_factory, incident, plan, at=minutes_ago(19))
    await link_model(session_factory)
    llm = answer("person A approved what person B requested; [REDACTED:EMAIL] gave no check.")

    await run_activity(reviewer(session_factory, llm=llm).review_oversight_queue)

    (review,) = [r for r in await reviews(session_factory) if r.decision_kind == "approval"]
    assert review.reason == "Lee Lead approved what Oli Oncall requested; a person gave no check."
    assert "Lee Lead" in review.checks[0] and "person A" not in review.checks[0]
    assert review.decision_summary.startswith("Lee Lead approved A01")


async def test_two_people_the_table_does_not_know_stay_told_apart(
    session_factory: Factory, seeded_catalog: None
) -> None:
    incident = await make_incident(session_factory)
    plan = await add_action(session_factory, incident, at=minutes_ago(20))
    await add_approval(session_factory, incident, plan, at=minutes_ago(19))
    await link_model(session_factory)
    llm = answer("person A approved what person B requested.")

    await run_activity(reviewer(session_factory, llm=llm).review_oversight_queue)

    (review,) = [r for r in await reviews(session_factory) if r.decision_kind == "approval"]
    assert review.reason == "person A approved what person B requested."
    assert "@" not in review.decision_summary and review.decision_summary.startswith("a person ")
