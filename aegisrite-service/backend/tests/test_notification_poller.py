"""The notifications poller (app.notifications.poller) against PostgreSQL: which events reach
which Teams and Email boxes, once, with retries. Teams goes through httpx's MockTransport and SMTP
through a stand-in for smtplib, so nothing leaves the machine.

Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

import asyncio
import json
import logging
import smtplib
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.activities.incidents import IncidentActivities
from app.integrations.secrets import SecretBox
from app.models.incident_event import IncidentEvent
from app.models.notification import NotificationDelivery
from app.models.product import Environment, Product
from app.models.system_map import MapSecret, MapVersion
from app.notifications.poller import FRESH, RETRY_MINUTES, Notifier
from app.notifications.senders import EmailSender, TeamsSender
from app.repositories.incident_event_repo import IncidentTimeline
from app.schemas.audit import AuditActor
from app.workflows.types import CloseIncidentRequest
from tests.fakes import run_activity
from tests.helpers import auth_headers
from tests.incident_helpers import execute_sql, raise_incident
from tests.test_notification_messages import FakeSMTP, FakeSMTPSSL

CONSOLE = "https://aegis.example.com"
WEBHOOK = "https://hooks.example.com/workflows/SECRET-TOKEN-123"
OTHER_WEBHOOK = "https://other.example.com/workflows/OTHER-TOKEN-456"
SECRET_BOX = SecretBox(Fernet.generate_key())
ACTOR = AuditActor.system("test")


def teams_box(cid: str = "teams-1", **values: Any) -> dict[str, Any]:
    return {
        "id": cid,
        "type": "teams",
        "name": "Ops channel",
        "x": 1,
        "y": 1,
        "values": {"min_priority": "Medium"} | values,
    }


def email_box(cid: str = "mail-1", **values: Any) -> dict[str, Any]:
    return {
        "id": cid,
        "type": "email",
        "name": "Ops mail",
        "x": 1,
        "y": 1,
        "values": {
            "host": "smtp.example.com",
            "port": 587,
            "security": "STARTTLS",
            "sender": "aegis@rite.digital",
            "recipients": ["ops@rite.digital"],
            "min_priority": "Medium",
        }
        | values,
    }


class Webhooks:
    """The Teams webhooks, as a MockTransport handler: what each got, and what each answers."""

    def __init__(self) -> None:
        self.posts: list[tuple[str, dict[str, Any]]] = []
        self.status: dict[str, int] = {}
        self.broken: set[str] = set()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host in self.broken:
            raise httpx.ConnectError(f"cannot reach {request.url}")
        self.posts.append((host, json.loads(request.content)))
        return httpx.Response(self.status.get(host, 202))

    def titles(self, host: str = "hooks.example.com") -> list[str]:
        return [
            p["attachments"][0]["content"]["body"][0]["text"] for h, p in self.posts if h == host
        ]


@pytest.fixture
def webhooks() -> Webhooks:
    return Webhooks()


@pytest.fixture
def smtp(monkeypatch: pytest.MonkeyPatch) -> type[FakeSMTP]:
    FakeSMTP.log = []
    FakeSMTP.fail_login = False
    FakeSMTP.refuse_recipients = False
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTPSSL)
    return FakeSMTP


def notifier(factory: async_sessionmaker[AsyncSession], webhooks: Webhooks) -> Notifier:
    return Notifier(
        factory,
        secrets=lambda: SECRET_BOX,
        teams=TeamsSender(transport=httpx.MockTransport(webhooks), resolve=lambda host: None),
        email=EmailSender(resolve=lambda host: None),
        console_base_url=CONSOLE,
    )


async def environment_id(factory: async_sessionmaker[AsyncSession]) -> uuid.UUID:
    async with factory() as session:
        found: uuid.UUID = (
            await session.execute(
                select(Environment.id)
                .join(Product, Product.id == Environment.product_id)
                .where(Product.key == "RITESYNC", Environment.key == "LOCAL_STACK")
            )
        ).scalar_one()
        return found


async def save_map(
    factory: async_sessionmaker[AsyncSession],
    boxes: list[dict[str, Any]],
    *,
    saved_at: datetime | None = None,
    secrets: dict[str, dict[str, str]] | None = None,
    number: int = 1,
    with_secrets: list[str] | None = None,
) -> None:
    """Save a map version with `boxes`, and the secrets of `with_secrets` (default: all boxes)
    as `secrets` says (box id -> field -> value) or as `_default_secrets` does."""
    env_id = await environment_id(factory)
    saved_at = saved_at or datetime.now(UTC) - timedelta(hours=1)
    async with factory() as session:
        session.add(
            MapVersion(
                environment_id=env_id,
                number=number,
                body={"components": boxes, "links": []},
                tests={},
                saved_by="admin@rite.digital",
                saved_at=saved_at,
                reason="Tell the team",
            )
        )
        for cid in with_secrets if with_secrets is not None else [b["id"] for b in boxes]:
            for field, value in (secrets or {}).get(cid, _default_secrets(cid)).items():
                session.add(
                    MapSecret(
                        environment_id=env_id,
                        component_id=cid,
                        field=field,
                        sealed=SECRET_BOX.seal(value),
                        hint="",
                        set_by="admin@rite.digital",
                    )
                )
        await session.commit()


def _default_secrets(cid: str) -> dict[str, str]:
    return {
        "teams-1": {"webhook": WEBHOOK},
        "teams-2": {"webhook": OTHER_WEBHOOK},
        "mail-1": {"password": "smtp-pass-9999"},
    }.get(cid, {})


async def open_incident(
    factory: async_sessionmaker[AsyncSession],
    *,
    priority: str = "HIGH",
    occurred_at: datetime | None = None,
    entity: str = "STG_O2C_ORDERS",
) -> str:
    changes: dict[str, Any] = {"entity": entity}
    if occurred_at is not None:
        changes["occurred_at"] = occurred_at.isoformat()
    incident_id, _ = await raise_incident(factory, **changes)
    await execute_sql(
        factory,
        "UPDATE incidents SET priority = :p WHERE id = CAST(:i AS uuid)",
        p=priority,
        i=incident_id,
    )
    return incident_id


async def add_event(
    factory: async_sessionmaker[AsyncSession],
    incident_id: str,
    event_type: str,
    data: dict[str, Any] | None = None,
    occurred_at: datetime | None = None,
) -> None:
    async with factory() as session:
        timeline = IncidentTimeline(session)
        await timeline.lock(uuid.UUID(incident_id))
        await timeline.append(
            uuid.UUID(incident_id),
            event_type,
            actor=ACTOR,
            data=data or {},
            occurred_at=occurred_at or datetime.now(UTC),
        )
        await session.commit()


def requested(step: str = "Restart the loader on stallion-01") -> dict[str, Any]:
    return {
        "approval_id": str(uuid.uuid4()),
        "action_code": "A01",
        "plan": [{"code": "A01", "preview": step}],
    }


async def close(factory: async_sessionmaker[AsyncSession], incident_id: str) -> None:
    await run_activity(
        IncidentActivities(factory).close_incident,
        CloseIncidentRequest(
            incident_id=incident_id,
            close_reason="fault_cleared",
            actor="system:test",
            actor_type="system",
            reason="The lock was released",
        ),
    )


async def deliveries(factory: async_sessionmaker[AsyncSession]) -> list[NotificationDelivery]:
    async with factory() as session:
        rows = await session.scalars(
            select(NotificationDelivery).order_by(NotificationDelivery.created_at)
        )
        return list(rows)


# --- The events ---


async def test_an_opened_incident_is_posted_to_a_teams_box_with_a_link(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None, webhooks: Webhooks
) -> None:
    await save_map(session_factory, [teams_box()])
    incident_id = await open_incident(session_factory)
    result = await notifier(session_factory, webhooks).run_pass()
    assert result.as_dict() == {"sent": 1, "failed": 0, "gave_up": 0}
    ((host, payload),) = webhooks.posts
    card = payload["attachments"][0]["content"]
    assert host == "hooks.example.com"
    assert card["body"][0]["text"].startswith("HIGH - Incident opened: ")
    assert card["actions"][0]["url"] == f"{CONSOLE}/#/incident/{incident_id}"
    (row,) = await deliveries(session_factory)
    assert (row.kind, row.channel, row.box_id, row.status, row.attempts) == (
        "opened",
        "teams",
        "teams-1",
        "sent",
        1,
    )
    assert (row.product, row.environment, str(row.incident_id)) == (
        "RITESYNC",
        "LOCAL_STACK",
        incident_id,
    )
    assert row.sent_at is not None and row.last_error is None


async def test_approvals_are_told_when_requested_escalated_and_expired(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None, webhooks: Webhooks
) -> None:
    await save_map(session_factory, [teams_box(min_priority="Critical")])
    # A Low incident: its opening isn't told to a Critical-only box, but its approvals are.
    incident_id = await open_incident(session_factory, priority="LOW")
    data = requested()
    await add_event(session_factory, incident_id, "APPROVAL_REQUESTED", data)
    await add_event(
        session_factory,
        incident_id,
        "APPROVAL_ESCALATED",
        {"approval_id": data["approval_id"], "expires_at": "2026-10-23T17:00:00+00:00"},
    )
    await add_event(
        session_factory,
        incident_id,
        "APPROVAL_EXPIRED",
        {
            "approval_id": data["approval_id"],
            "reason": "Nobody decided before the approval expired",
        },
    )
    await notifier(session_factory, webhooks).run_pass()
    titles = webhooks.titles()
    assert [t.split(": ")[0] for t in titles] == [
        "LOW - Approval needed",
        "LOW - Approval still waiting",
        "LOW - Approval expired",
    ]
    asked = webhooks.posts[0][1]["attachments"][0]["content"]["body"]
    assert any(b.get("text") == "- A01: Restart the loader on stallion-01" for b in asked)
    kinds = sorted(r.kind for r in await deliveries(session_factory))
    assert kinds == ["approval_escalated", "approval_expired", "approval_requested"]


async def test_the_priority_of_a_box_filters_opened_and_closed_but_not_approvals(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None, webhooks: Webhooks
) -> None:
    await save_map(
        session_factory,
        [teams_box("teams-1", min_priority="High"), teams_box("teams-2", min_priority="Low")],
    )
    medium = await open_incident(session_factory, priority="MEDIUM", entity="ONE")
    high = await open_incident(session_factory, priority="HIGH", entity="TWO")
    await add_event(session_factory, medium, "APPROVAL_REQUESTED", requested())
    n = notifier(session_factory, webhooks)
    await n.run_pass()
    high_only = webhooks.titles("hooks.example.com")
    everything = webhooks.titles("other.example.com")
    assert sorted(t.split(": ")[0] for t in high_only) == [
        "HIGH - Incident opened",
        "MEDIUM - Approval needed",
    ]
    assert sorted(t.split(": ")[0] for t in everything) == [
        "HIGH - Incident opened",
        "MEDIUM - Approval needed",
        "MEDIUM - Incident opened",
    ]
    # Closing follows the same filter: the High box heard about `high` only.
    await close(session_factory, medium)
    await close(session_factory, high)
    await n.run_pass()
    assert [t.split(": ")[0] for t in webhooks.titles("hooks.example.com")][-1:] == [
        "HIGH - Incident closed"
    ]
    assert len([t for t in webhooks.titles("other.example.com") if "closed" in t]) == 2


async def test_a_box_is_never_told_what_happened_before_it_was_saved(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None, webhooks: Webhooks
) -> None:
    now = datetime.now(UTC)
    # Opened ten minutes ago, then the box was saved: nothing to replay.
    await save_map(session_factory, [teams_box()], saved_at=now - timedelta(minutes=5))
    await open_incident(session_factory, occurred_at=now - timedelta(minutes=10))
    await notifier(session_factory, webhooks).run_pass()
    assert webhooks.posts == []
    # Opened after the save: told.
    await open_incident(session_factory, occurred_at=now - timedelta(minutes=1), entity="NEW")
    await notifier(session_factory, webhooks).run_pass()
    assert len(webhooks.posts) == 1


async def test_nothing_older_than_fifteen_minutes_is_sent_even_to_an_old_box(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None, webhooks: Webhooks
) -> None:
    now = datetime.now(UTC)
    await save_map(session_factory, [teams_box()], saved_at=now - timedelta(days=3))
    await open_incident(session_factory, occurred_at=now - FRESH - timedelta(minutes=1))
    await open_incident(session_factory, occurred_at=now - timedelta(minutes=14), entity="RECENT")
    await notifier(session_factory, webhooks).run_pass()
    assert len(webhooks.posts) == 1


async def test_an_incident_closing_is_told_only_to_a_box_that_was_told_it_opened(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None, webhooks: Webhooks
) -> None:
    now = datetime.now(UTC)
    # Opened before the second box existed: it never heard of the incident.
    await save_map(session_factory, [teams_box("teams-1")], saved_at=now - timedelta(hours=1))
    incident_id = await open_incident(session_factory)
    n = notifier(session_factory, webhooks)
    await n.run_pass()
    assert len(webhooks.posts) == 1
    await save_map(
        session_factory,
        [teams_box("teams-1"), teams_box("teams-2")],
        number=2,
        saved_at=datetime.now(UTC),
        with_secrets=["teams-2"],
    )
    await close(session_factory, incident_id)
    await n.run_pass()
    assert [t.split(": ")[0] for t in webhooks.titles("hooks.example.com")] == [
        "HIGH - Incident opened",
        "HIGH - Incident closed",
    ]
    assert webhooks.titles("other.example.com") == []


async def test_a_closing_waits_for_its_opened_message_to_be_sent(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None, webhooks: Webhooks
) -> None:
    await save_map(session_factory, [teams_box()])
    incident_id = await open_incident(session_factory)
    webhooks.status["hooks.example.com"] = 500
    n = notifier(session_factory, webhooks)
    await n.run_pass()  # the opened message fails
    await close(session_factory, incident_id)
    await n.run_pass()
    assert [r.kind for r in await deliveries(session_factory)] == ["opened"]  # no closed row yet
    webhooks.status["hooks.example.com"] = 202
    later = datetime.now(UTC) + timedelta(minutes=2)
    await n.run_pass(now=later)  # the retry succeeds ...
    await n.run_pass(now=later + timedelta(seconds=15))  # ... and then the closing goes
    assert [(r.kind, r.status) for r in await deliveries(session_factory)] == [
        ("opened", "sent"),
        ("closed", "sent"),
    ]


async def test_a_suspected_incident_is_told_when_a_person_confirms_it(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None, webhooks: Webhooks
) -> None:
    await save_map(session_factory, [teams_box()])
    incident_id = await open_incident(session_factory)
    # Stand in for a suspected detection: its first entry says so, and nothing is told yet.
    await execute_sql(
        session_factory,
        "UPDATE incident_events SET data = data || '{\"suspected\": true}'::jsonb "
        "WHERE incident_id = CAST(:i AS uuid) AND seq = 1",
        i=incident_id,
    )
    n = notifier(session_factory, webhooks)
    await n.run_pass()
    assert webhooks.posts == []
    await add_event(session_factory, incident_id, "CONFIRMED", {"reason": "Looks real"})
    await n.run_pass()
    assert [t.split(": ")[0] for t in webhooks.titles()] == ["HIGH - Incident opened"]


async def test_an_incident_raised_during_a_storm_leaves_its_alert_to_the_storm_summary(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None, webhooks: Webhooks
) -> None:
    await save_map(session_factory, [teams_box()])
    incident_id = await open_incident(session_factory)
    # Stand in for a detection raised during a storm: its first entry says so.
    await execute_sql(
        session_factory,
        "UPDATE incident_events SET data = data || '{\"storm\": true}'::jsonb "
        "WHERE incident_id = CAST(:i AS uuid) AND seq = 1",
        i=incident_id,
    )
    await notifier(session_factory, webhooks).run_pass()
    assert webhooks.posts == []


async def test_a_later_detection_on_an_open_incident_is_not_a_new_incident(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None, webhooks: Webhooks
) -> None:
    await save_map(session_factory, [teams_box()])
    incident_id = await open_incident(session_factory)
    await add_event(session_factory, incident_id, "DETECTED", {"summary": "again"})
    await notifier(session_factory, webhooks).run_pass()
    assert len(webhooks.posts) == 1


# --- Once ---


async def test_two_passes_send_once(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None, webhooks: Webhooks
) -> None:
    await save_map(session_factory, [teams_box()])
    await open_incident(session_factory)
    n = notifier(session_factory, webhooks)
    await n.run_pass()
    await n.run_pass()
    assert len(webhooks.posts) == 1
    assert len(await deliveries(session_factory)) == 1


async def test_passes_that_overlap_send_once(
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    webhooks: Webhooks,
    smtp: type[FakeSMTP],
) -> None:
    await save_map(session_factory, [teams_box(), email_box()])
    for n in range(3):
        await open_incident(session_factory, entity=f"E{n}")
    passes = [notifier(session_factory, webhooks) for _ in range(4)]
    await asyncio.gather(*(p.run_pass() for p in passes))
    assert len(webhooks.posts) == 3
    assert len([e for e in smtp.log if e[0] == "send"]) == 3
    rows = await deliveries(session_factory)
    assert (
        len(rows) == 6
        and {r.status for r in rows} == {"sent"}
        and {r.attempts for r in rows} == {1}
    )


# --- Retries ---


async def test_a_failed_send_is_retried_after_1_2_4_and_8_minutes_then_given_up(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None, webhooks: Webhooks
) -> None:
    await save_map(session_factory, [teams_box()])
    await open_incident(session_factory)
    webhooks.status["hooks.example.com"] = 500
    n = notifier(session_factory, webhooks)
    now = datetime.now(UTC)
    await n.run_pass(now=now)
    for attempt, minutes in enumerate(RETRY_MINUTES, start=1):
        (row,) = await deliveries(session_factory)
        assert (row.status, row.attempts) == ("failed", attempt)
        assert row.next_attempt_at == now + timedelta(minutes=minutes)
        assert row.last_error == "Teams refused the card (HTTP 500)"
        # Not yet due: nothing happens.
        await n.run_pass(now=now + timedelta(minutes=minutes) - timedelta(seconds=1))
        assert len(webhooks.posts) == attempt
        now = now + timedelta(minutes=minutes)
        await n.run_pass(now=now)
    (row,) = await deliveries(session_factory)
    assert (row.status, row.attempts, row.next_attempt_at) == ("gave_up", 5, None)
    assert len(webhooks.posts) == 5
    # Given up is final.
    await n.run_pass(now=now + timedelta(hours=2))
    assert len(webhooks.posts) == 5


async def test_a_retry_that_succeeds_marks_it_sent(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None, webhooks: Webhooks
) -> None:
    await save_map(session_factory, [teams_box()])
    await open_incident(session_factory)
    webhooks.status["hooks.example.com"] = 503
    n = notifier(session_factory, webhooks)
    now = datetime.now(UTC)
    await n.run_pass(now=now)
    webhooks.status["hooks.example.com"] = 200
    result = await n.run_pass(now=now + timedelta(minutes=1))
    assert result.sent == 1
    (row,) = await deliveries(session_factory)
    assert (row.status, row.attempts, row.last_error, row.next_attempt_at) == (
        "sent",
        2,
        None,
        None,
    )
    assert row.sent_at is not None


async def test_a_retry_for_a_box_taken_off_the_map_is_given_up(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None, webhooks: Webhooks
) -> None:
    await save_map(session_factory, [teams_box()])
    await open_incident(session_factory)
    webhooks.status["hooks.example.com"] = 500
    n = notifier(session_factory, webhooks)
    now = datetime.now(UTC)
    await n.run_pass(now=now)
    await execute_sql(session_factory, "DELETE FROM map_versions")
    await n.run_pass(now=now + timedelta(minutes=1))
    (row,) = await deliveries(session_factory)
    assert row.status == "gave_up" and "no longer on the saved map" in (row.last_error or "")


# --- A broken box, and secrets ---


async def test_a_broken_box_does_not_stop_the_others_or_later_events(
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    webhooks: Webhooks,
    smtp: type[FakeSMTP],
) -> None:
    await save_map(
        session_factory,
        [teams_box("teams-1"), teams_box("teams-2"), email_box("mail-1")],
    )
    webhooks.broken.add("hooks.example.com")  # the first Teams box can't be reached
    await open_incident(session_factory, entity="ONE")
    await open_incident(session_factory, entity="TWO")
    result = await notifier(session_factory, webhooks).run_pass()
    assert result.as_dict() == {"sent": 4, "failed": 2, "gave_up": 0}
    assert len(webhooks.titles("other.example.com")) == 2
    assert len([e for e in smtp.log if e[0] == "send"]) == 2
    by_box = {(r.box_id, r.status) for r in await deliveries(session_factory)}
    assert by_box == {("teams-1", "failed"), ("teams-2", "sent"), ("mail-1", "sent")}


async def test_a_box_with_nothing_to_send_with_fails_with_a_sentence(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None, webhooks: Webhooks
) -> None:
    await save_map(
        session_factory,
        [teams_box("teams-1"), email_box("mail-1", recipients=[])],
        secrets={"teams-1": {}},
    )
    await open_incident(session_factory)
    await notifier(session_factory, webhooks).run_pass()
    errors = {r.box_id: r.last_error for r in await deliveries(session_factory)}
    assert errors == {
        "teams-1": "The box has no webhook address",
        "mail-1": "The box has no To address",
    }


async def test_secrets_never_reach_the_table_or_the_log(
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    webhooks: Webhooks,
    smtp: type[FakeSMTP],
    caplog: pytest.LogCaptureFixture,
) -> None:
    await save_map(
        session_factory,
        [teams_box("teams-1"), teams_box("teams-2"), email_box("mail-1", username="svc")],
    )
    webhooks.broken.add("hooks.example.com")
    webhooks.status["other.example.com"] = 400
    smtp.fail_login = True
    await open_incident(session_factory)
    caplog.set_level(logging.DEBUG)
    result = await notifier(session_factory, webhooks).run_pass()
    assert result.failed == 3
    stored = " ".join(r.last_error or "" for r in await deliveries(session_factory))
    assert stored.count("(") >= 1 and "ConnectError" in stored
    everything = stored + " " + caplog.text
    for secret in (
        "SECRET-TOKEN",
        "OTHER-TOKEN",
        "hooks.example.com/",
        "smtp-pass-9999",
        "workflows/",
    ):
        assert secret not in everything
    assert "Notification failed" in caplog.text


async def test_an_unreadable_secret_fails_the_message_not_the_pass(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None, webhooks: Webhooks
) -> None:
    await save_map(session_factory, [teams_box()])
    await open_incident(session_factory)
    other_key = SecretBox(Fernet.generate_key())
    n = Notifier(
        session_factory,
        secrets=lambda: other_key,
        teams=TeamsSender(transport=httpx.MockTransport(webhooks), resolve=lambda host: None),
        console_base_url=CONSOLE,
    )
    result = await n.run_pass()
    assert result.failed == 1 and webhooks.posts == []
    (row,) = await deliveries(session_factory)
    assert "integrations key" in (row.last_error or "")


# --- The Email box ---


async def test_an_email_box_is_sent_the_incident_with_its_recipients(
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    webhooks: Webhooks,
    smtp: type[FakeSMTP],
) -> None:
    await save_map(
        session_factory,
        [email_box(recipients=["ops@rite.digital", "oncall@rite.digital"], username="svc")],
    )
    await open_incident(session_factory)
    await notifier(session_factory, webhooks).run_pass()
    assert ("login", "svc", "smtp-pass-9999") in smtp.log
    (sent,) = [e for e in smtp.log if e[0] == "send"]
    assert sent[1:3] == ("aegis@rite.digital", ["ops@rite.digital", "oncall@rite.digital"])
    assert sent[3].startswith("[HIGH] Incident opened: ") and sent[3].endswith("(LOCAL_STACK)")
    (row,) = await deliveries(session_factory)
    assert (row.channel, row.status) == ("email", "sent")


async def test_an_email_box_set_to_critical_ignores_a_high_incident(
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    webhooks: Webhooks,
    smtp: type[FakeSMTP],
) -> None:
    await save_map(session_factory, [email_box(min_priority="Critical")])
    await open_incident(session_factory, priority="HIGH")
    await notifier(session_factory, webhooks).run_pass()
    assert [e for e in smtp.log if e[0] == "send"] == []
    assert await deliveries(session_factory) == []


# --- Seeing the deliveries ---


async def test_an_admin_can_list_the_latest_deliveries(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    webhooks: Webhooks,
) -> None:
    await save_map(session_factory, [teams_box()])
    for n in range(3):
        await open_incident(session_factory, entity=f"E{n}")
    await notifier(session_factory, webhooks).run_pass()
    admin = await auth_headers(db_client, "Admin")
    listed = await db_client.get("/api/v1/notifications/deliveries?limit=2", headers=admin)
    assert listed.status_code == 200
    rows = listed.json()["data"]
    assert len(rows) == 2
    assert {"status", "attempts", "last_error", "channel", "box_id", "kind"} <= rows[0].keys()
    assert "webhook" not in json.dumps(rows).lower()
    operator = await auth_headers(db_client, "Operator")
    assert (
        await db_client.get("/api/v1/notifications/deliveries", headers=operator)
    ).status_code == 403


async def test_the_timeline_is_untouched(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None, webhooks: Webhooks
) -> None:
    await save_map(session_factory, [teams_box()])
    incident_id = await open_incident(session_factory)
    await notifier(session_factory, webhooks).run_pass()
    async with session_factory() as session:
        types = list(
            await session.scalars(
                select(IncidentEvent.type).where(
                    IncidentEvent.incident_id == uuid.UUID(incident_id)
                )
            )
        )
    assert types == ["DETECTED"]
