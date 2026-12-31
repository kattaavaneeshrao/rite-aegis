# ruff: noqa: F811  (the imported fixtures are used by name)
"""The Email channel of Settings (app.services.email_settings, app.api.v1.notification_email) and
how the poller sends through it: the default recipients and the people involved, the kinds of
event, the password that is never shown, Send test email, and the .env fallback.

SMTP goes through the stand-in for smtplib the other notification tests use, so nothing leaves
the machine. Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

import json
import smtplib
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.v1.maps import get_secret_box
from app.api.v1.notification_email import _recent_tests, get_email_sender
from app.core.config import settings
from app.main import app
from app.models.audit import AuditBlock
from app.models.email_settings import EmailSettings
from app.models.person import Person
from app.notifications import message as msg
from app.notifications.recipients import merge
from app.notifications.senders import EmailSender
from app.services import email_settings
from tests.helpers import auth_headers
from tests.incident_helpers import execute_sql
from tests.test_notification_messages import FakeSMTP
from tests.test_notification_poller import (  # noqa: F401  (the fixtures)
    SECRET_BOX,
    Webhooks,
    add_event,
    deliveries,
    notifier,
    open_incident,
    requested,
    smtp,
    webhooks,
)

URL = "/api/v1/settings/notifications/email"
PASSWORD = "smtp-secret-pw-4321"
BODY: dict[str, Any] = {
    "enabled": True,
    "host": "smtp.example.com",
    "port": 587,
    "security": "STARTTLS",
    "username": "aegis-mailer",
    "sender": "aegis@rite.digital",
    "recipients": ["Ops@rite.digital", "oncall@rite.digital"],
    "include_involved": True,
    "min_priority": "Medium",
    "events": list(email_settings.DEFAULT_EVENTS),
    "reason": "Tell the team by email",
}


@pytest.fixture
def mail_api(smtp: type[FakeSMTP]) -> Iterator[type[FakeSMTP]]:
    app.dependency_overrides[get_secret_box] = lambda: SECRET_BOX
    app.dependency_overrides[get_email_sender] = lambda: EmailSender(resolve=lambda host: None)
    _recent_tests.clear()
    yield smtp
    app.dependency_overrides.pop(get_secret_box, None)
    app.dependency_overrides.pop(get_email_sender, None)
    _recent_tests.clear()


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("smtp_host", "smtp_from", "smtp_password", "smtp_username", "smtp_recipients"):
        monkeypatch.setattr(settings, name, "")


async def configure(
    factory: async_sessionmaker[AsyncSession], **changes: Any
) -> email_settings.EmailConfig:
    values: dict[str, Any] = {k: v for k, v in BODY.items() if k != "reason"}
    values |= {"password": PASSWORD} | changes
    async with factory() as session:
        config = await email_settings.save(
            session, box=SECRET_BOX, actor="admin@aegis.test", reason="Set up email", **values
        )
        await session.commit()
        return config


def mails(smtp: type[FakeSMTP]) -> list[tuple[Any, ...]]:
    return [e for e in smtp.log if e[0] == "send"]


# --- Settings API ---


async def test_the_settings_start_from_the_environment_and_need_an_admin(
    db_client: AsyncClient, clean_env: None, mail_api: type[FakeSMTP]
) -> None:
    admin = await auth_headers(db_client, "Admin")
    data = (await db_client.get(URL, headers=admin)).json()["data"]
    assert (data["source"], data["enabled"], data["configured"]) == ("environment", False, False)
    assert data["password_set"] is False and data["recipients"] == []
    kinds = {e["kind"]: e["enabled"] for e in data["events"]}
    assert set(kinds) == set(email_settings.EVENT_LABELS) and kinds[msg.WATCH_CLOSED] is False
    operator = await auth_headers(db_client, "Operator")
    assert (await db_client.get(URL, headers=operator)).status_code == 403
    assert (await db_client.put(URL, json=BODY, headers=operator)).status_code == 403
    assert (await db_client.post(f"{URL}/test", json={}, headers=operator)).status_code == 403


async def test_the_environment_values_show_when_nothing_is_saved(
    db_client: AsyncClient, clean_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "smtp_host", "relay.example.com")
    monkeypatch.setattr(settings, "smtp_from", "aegis@example.com")
    monkeypatch.setattr(settings, "smtp_password", "env-password-1234")
    monkeypatch.setattr(settings, "smtp_recipients", "a@example.com, b@example.com, nonsense")
    data = (await db_client.get(URL, headers=await auth_headers(db_client, "Admin"))).json()["data"]
    assert (data["source"], data["enabled"], data["host"]) == (
        "environment",
        True,
        "relay.example.com",
    )
    assert data["recipients"] == ["a@example.com", "b@example.com"]
    assert (data["password_set"], data["password_hint"]) == (True, "1234")
    assert "env-password" not in json.dumps(data)


async def test_saving_stores_the_password_sealed_and_never_returns_it(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    clean_env: None,
    mail_api: type[FakeSMTP],
) -> None:
    admin = await auth_headers(db_client, "Admin")
    saved = await db_client.put(URL, json=BODY | {"password": PASSWORD}, headers=admin)
    assert saved.status_code == 200, saved.text
    data = saved.json()["data"]
    assert data["source"] == "settings" and data["recipients"] == [
        "ops@rite.digital",
        "oncall@rite.digital",
    ]
    assert (data["password_set"], data["password_hint"]) == (True, "4321")
    assert PASSWORD not in saved.text
    assert PASSWORD not in (await db_client.get(URL, headers=admin)).text
    async with session_factory() as session:
        row = await session.get(EmailSettings, 1)
        assert row is not None and row.password_sealed and PASSWORD not in row.password_sealed
        assert SECRET_BOX.open(row.password_sealed) == PASSWORD
        blocks = list(await session.scalars(select(AuditBlock)))
    changed = [b for b in blocks if b.event_type == "EMAIL_SETTINGS_CHANGED"]
    assert len(changed) == 1 and PASSWORD not in json.dumps(changed[0].payload)
    assert changed[0].payload["to"]["password"] == "changed"
    # Left out, the password stays; an empty one removes it.
    again = await db_client.put(URL, json=BODY | {"port": 465, "security": "TLS"}, headers=admin)
    assert again.json()["data"]["password_set"] is True and again.json()["data"]["port"] == 465
    gone = await db_client.put(URL, json=BODY | {"password": ""}, headers=admin)
    assert gone.json()["data"]["password_set"] is False


async def test_a_bad_setting_is_refused_with_a_reason(
    db_client: AsyncClient, clean_env: None, mail_api: type[FakeSMTP]
) -> None:
    admin = await auth_headers(db_client, "Admin")

    async def refused(**changes: Any) -> str:
        resp = await db_client.put(URL, json=BODY | changes, headers=admin)
        assert resp.status_code == 422, resp.text
        return str(resp.json())

    assert "EMAIL_RECIPIENT" in await refused(recipients=["not-an-address"])
    assert "EMAIL_SENDER" in await refused(sender="nobody")
    assert "EMAIL_EVENT" in await refused(events=["opened", "made_up"])
    assert "EMAIL_PRIORITY" in await refused(min_priority="Urgent")
    assert "EMAIL_INCOMPLETE" in await refused(host="")
    await refused(security="SSL")
    await refused(port=0)


# --- Send test email ---


async def test_send_test_email_uses_the_saved_settings_and_hides_the_password(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    clean_env: None,
    mail_api: type[FakeSMTP],
) -> None:
    admin = await auth_headers(db_client, "Admin")
    unsaved = await db_client.post(f"{URL}/test", json={}, headers=admin)
    assert unsaved.status_code == 422
    await configure(session_factory)
    sent = await db_client.post(f"{URL}/test", json={}, headers=admin)
    assert sent.status_code == 200 and sent.json()["data"]["ok"] is True
    assert ("login", "aegis-mailer", PASSWORD) in mail_api.log
    (mail,) = mails(mail_api)
    assert mail[1:] == (
        "aegis@rite.digital",
        ["ops@rite.digital", "oncall@rite.digital"],
        "[Aegis] Connection test",
    )
    other = await db_client.post(f"{URL}/test", json={"to": ["me@rite.digital"]}, headers=admin)
    assert other.json()["data"]["detail"] == "Test message sent to me@rite.digital"
    assert mails(mail_api)[-1][2] == ["me@rite.digital"]
    bad = await db_client.post(f"{URL}/test", json={"to": ["nonsense"]}, headers=admin)
    assert bad.status_code == 422
    mail_api.fail_login = True
    failed = await db_client.post(f"{URL}/test", json={}, headers=admin)
    body = failed.json()["data"]
    assert body["ok"] is False and PASSWORD not in failed.text
    assert "user name or password" in body["detail"]


async def test_send_test_email_is_rate_limited(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    clean_env: None,
    mail_api: type[FakeSMTP],
) -> None:
    admin = await auth_headers(db_client, "Admin")
    await configure(session_factory)
    codes = [
        (await db_client.post(f"{URL}/test", json={}, headers=admin)).status_code for _ in range(7)
    ]
    assert codes == [200] * 5 + [429] * 2


# --- Sending events ---


async def add_person(factory: async_sessionmaker[AsyncSession], email: str, **changes: Any) -> None:
    async with factory() as session:
        session.add(
            Person(
                email=email,
                name=changes.pop("name", "Priya"),
                roles=["Operator"],
                password_hash=None,
                active=changes.pop("active", True),
                created_by="admin@aegis.test",
                created_at=datetime.now(UTC),
                updated_by="admin@aegis.test",
                updated_at=datetime.now(UTC),
            )
        )
        await session.commit()


async def test_an_opened_incident_is_mailed_to_the_defaults_and_the_incident_owner(
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    clean_env: None,
    webhooks: Webhooks,
    smtp: type[FakeSMTP],
) -> None:
    await configure(session_factory)
    incident_id = await open_incident(session_factory)
    await execute_sql(
        session_factory,
        "UPDATE incidents SET owner_contact = 'Owner@Rite.Digital' WHERE id = CAST(:i AS uuid)",
        i=incident_id,
    )
    result = await notifier(session_factory, webhooks).run_pass()
    assert result.as_dict() == {"sent": 1, "failed": 0, "gave_up": 0}
    (mail,) = mails(smtp)
    assert mail[1:3] == (
        "aegis@rite.digital",
        ["ops@rite.digital", "oncall@rite.digital", "owner@rite.digital"],
    )
    assert mail[3].startswith("[HIGH] Incident opened: ")
    assert ("login", "aegis-mailer", PASSWORD) in smtp.log
    (row,) = await deliveries(session_factory)
    assert (row.channel, row.box_id, row.kind, row.status) == (
        "email",
        "settings-email",
        "opened",
        "sent",
    )
    # The same event is not mailed again by the next pass.
    again = await notifier(session_factory, webhooks).run_pass()
    assert again.as_dict() == {"sent": 0, "failed": 0, "gave_up": 0}
    assert len(mails(smtp)) == 1


async def test_the_approver_of_a_code_fix_and_the_requester_are_mailed_when_known_people(
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    clean_env: None,
    webhooks: Webhooks,
    smtp: type[FakeSMTP],
) -> None:
    await configure(session_factory, min_priority="Low")
    await add_person(session_factory, "priya@rite.digital")
    await add_person(session_factory, "left@rite.digital", active=False)
    incident_id = await open_incident(session_factory, priority="LOW")
    await add_event(
        session_factory,
        incident_id,
        "CODE_FIX_QUESTION",
        {"approver": "Priya@rite.digital", "question": "Which branch?"},
    )
    await add_event(
        session_factory,
        incident_id,
        "CODE_FIX_READY",
        {"approver": "left@rite.digital", "pr_url": "https://github.com/x/y/pull/1"},
    )
    await notifier(session_factory, webhooks).run_pass()
    by_subject = {e[3].split(":")[0]: e[2] for e in mails(smtp)}
    assert by_subject["[Aegis] The coding agent needs an answer"] == [
        "ops@rite.digital",
        "oncall@rite.digital",
        "priya@rite.digital",
    ]
    # A person who is no longer active is not mailed.
    assert by_subject["[Aegis] PR ready for review"] == ["ops@rite.digital", "oncall@rite.digital"]


async def test_the_people_involved_can_be_left_out(
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    clean_env: None,
    webhooks: Webhooks,
    smtp: type[FakeSMTP],
) -> None:
    await configure(session_factory, include_involved=False)
    incident_id = await open_incident(session_factory)
    await execute_sql(
        session_factory,
        "UPDATE incidents SET owner_contact = 'owner@rite.digital' WHERE id = CAST(:i AS uuid)",
        i=incident_id,
    )
    await notifier(session_factory, webhooks).run_pass()
    assert mails(smtp)[0][2] == ["ops@rite.digital", "oncall@rite.digital"]


async def test_only_the_chosen_kinds_and_priorities_are_mailed(
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    clean_env: None,
    webhooks: Webhooks,
    smtp: type[FakeSMTP],
) -> None:
    await configure(session_factory, events=[msg.APPROVAL_REQUESTED], min_priority="High")
    incident_id = await open_incident(session_factory)
    await add_event(session_factory, incident_id, "APPROVAL_REQUESTED", requested())
    await add_event(session_factory, incident_id, "APPROVAL_ESCALATED", requested())
    await add_event(session_factory, incident_id, "CODE_CHANGE_NEEDED", {"code_change": "x"})
    result = await notifier(session_factory, webhooks).run_pass()
    assert result.sent == 1
    (row,) = await deliveries(session_factory)
    assert row.kind == "approval_requested"
    (mail,) = mails(smtp)
    assert "Approval needed" in mail[3]
    # Saving the settings starts them afresh: what happened before is not mailed, what happens
    # after is, in the kinds now chosen.
    await configure(session_factory, events=list(email_settings.DEFAULT_EVENTS))
    await add_event(session_factory, incident_id, "APPROVAL_ESCALATED", requested())
    await notifier(session_factory, webhooks).run_pass()
    assert sorted(r.kind for r in await deliveries(session_factory)) == [
        "approval_escalated",
        "approval_requested",
    ]


async def test_the_mail_has_text_html_and_a_link_to_the_incident_but_no_action_buttons(
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    clean_env: None,
    webhooks: Webhooks,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[Any] = []

    def capture(self: Any, message: Any, from_addr: str, to_addrs: list[str]) -> None:
        sent.append(message)

    monkeypatch.setattr(FakeSMTP, "send_message", capture)
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    await configure(session_factory)
    incident_id = await open_incident(session_factory)
    await add_event(session_factory, incident_id, "APPROVAL_REQUESTED", requested())
    await notifier(session_factory, webhooks).run_pass()
    assert len(sent) == 2
    for message in sent:
        plain = message.get_body(("plain",)).get_content()
        page = message.get_body(("html",)).get_content()
        link = f"https://aegis.example.com/#/incident/{incident_id}"
        assert link in plain and link in page
        assert "/act" not in plain and "works once" not in plain


async def test_a_failed_mail_is_retried_and_the_error_holds_no_secret(
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    clean_env: None,
    webhooks: Webhooks,
    smtp: type[FakeSMTP],
) -> None:
    await configure(session_factory)
    await open_incident(session_factory)
    smtp.fail_login = True
    n = notifier(session_factory, webhooks)
    first = await n.run_pass()
    assert first.as_dict() == {"sent": 0, "failed": 1, "gave_up": 0}
    (row,) = await deliveries(session_factory)
    assert row.status == "failed" and row.attempts == 1
    assert row.last_error and PASSWORD not in row.last_error
    smtp.fail_login = False
    later = datetime.now(UTC).replace(microsecond=0)
    again = await n.run_pass(later + timedelta(minutes=2))
    assert again.sent == 1
    (row,) = await deliveries(session_factory)
    assert (row.status, row.attempts) == ("sent", 2)


async def test_no_recipients_is_a_visible_failure(
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    clean_env: None,
    webhooks: Webhooks,
    smtp: type[FakeSMTP],
) -> None:
    await configure(session_factory, recipients=[])
    await open_incident(session_factory)
    await notifier(session_factory, webhooks).run_pass()
    (row,) = await deliveries(session_factory)
    assert row.status == "failed" and "no recipients" in (row.last_error or "")
    assert mails(smtp) == []


async def test_switched_off_means_no_mail(
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    clean_env: None,
    webhooks: Webhooks,
    smtp: type[FakeSMTP],
) -> None:
    await configure(session_factory, enabled=False)
    await open_incident(session_factory)
    await notifier(session_factory, webhooks).run_pass()
    assert mails(smtp) == [] and await deliveries(session_factory) == []


async def test_the_environment_values_send_mail_when_nothing_is_saved(
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    clean_env: None,
    webhooks: Webhooks,
    smtp: type[FakeSMTP],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "smtp_host", "relay.example.com")
    monkeypatch.setattr(settings, "smtp_from", "aegis@example.com")
    monkeypatch.setattr(settings, "smtp_recipients", "team@example.com")
    monkeypatch.setattr(settings, "smtp_password", "env-pw-9876")
    monkeypatch.setattr(settings, "smtp_username", "envuser")
    await open_incident(session_factory)
    await notifier(session_factory, webhooks).run_pass()
    (mail,) = mails(smtp)
    assert mail[1:3] == ("aegis@example.com", ["team@example.com"])
    assert ("login", "envuser", "env-pw-9876") in smtp.log


async def test_a_saved_empty_field_falls_back_to_the_environment(
    session_factory: async_sessionmaker[AsyncSession],
    clean_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "smtp_host", "relay.example.com")
    monkeypatch.setattr(settings, "smtp_from", "aegis@example.com")
    config = await configure(session_factory, host="", sender="", password=None)
    assert (config.host, config.sender, config.source) == (
        "relay.example.com",
        "aegis@example.com",
        "settings",
    )


async def test_a_saved_empty_recipient_list_stays_empty(
    session_factory: async_sessionmaker[AsyncSession],
    clean_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "smtp_recipients", "team@example.com")
    config = await configure(session_factory, recipients=[])
    assert config.recipients == ()
    async with session_factory() as session:
        assert (await email_settings.load(session)).recipients == ()


async def test_the_from_address_is_exactly_one_address(
    session_factory: async_sessionmaker[AsyncSession], clean_env: None
) -> None:
    for bad in ("a@x.com, b@x.com", "a@x.com b@x.com"):
        with pytest.raises(email_settings.EmailSettingsError) as caught:
            await configure(session_factory, sender=bad)
        assert caught.value.code == "EMAIL_SENDER"
    assert (await configure(session_factory, sender=" a@x.com ")).sender == "a@x.com"


# --- Small things ---


def test_merge_keeps_order_and_drops_repeats() -> None:
    assert merge(["A@x.com", "b@x.com"], ["a@x.com", "c@x.com"]) == [
        "a@x.com",
        "b@x.com",
        "c@x.com",
    ]


async def test_the_table_is_reset_between_tests(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        count = await session.scalar(text("SELECT count(*) FROM notification_email_settings"))
    assert count == 0


async def test_a_saved_password_is_not_kept_for_a_new_smtp_server(
    db_client: AsyncClient, clean_env: None, mail_api: type[FakeSMTP]
) -> None:
    admin = await auth_headers(db_client, "Admin")
    await db_client.put(URL, json=BODY | {"password": PASSWORD}, headers=admin)

    moved = await db_client.put(URL, json=BODY | {"host": "smtp.attacker.example"}, headers=admin)
    assert (moved.status_code, moved.json()["error"]["code"]) == (
        422,
        "EMAIL_PASSWORD_NEEDS_REENTRY",
    )
    again = await db_client.put(
        URL,
        json=BODY | {"host": "smtp.attacker.example", "password": "new-pass-5678"},
        headers=admin,
    )
    assert again.status_code == 200
