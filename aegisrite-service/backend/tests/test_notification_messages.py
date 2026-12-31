"""What Teams and Email boxes are sent (app.notifications): the card and the email for each kind
of event, and the two senders, with no real network: Teams through httpx's MockTransport, SMTP
through a stand-in for smtplib's classes. The Test button for both boxes is checked here too."""

import json
import smtplib
from datetime import UTC, datetime
from email.message import EmailMessage
from typing import Any

import httpx
import pytest

from app.celery_app import NOTIFICATIONS_TASK, celery_app
from app.integrations.testers import ConnectionTester
from app.notifications import message as msg
from app.notifications.message import NoticeEvent
from app.notifications.senders import (
    DeliveryError,
    EmailSender,
    SmtpSettings,
    TeamsSender,
    safe_text,
)
from tests.fake_secrets import fake_password

AT = datetime(2026, 10, 23, 9, 41, tzinfo=UTC)
SMTP_LOGIN = fake_password()
LINK = "https://aegis.example.com/#/incident/7d4f"
WEBHOOK = "https://hooks.example.com/workflows/SECRET-TOKEN-123"


def notice(kind: str = msg.OPENED, **changes: Any) -> NoticeEvent:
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


def approval(kind: str = msg.APPROVAL_REQUESTED, **changes: Any) -> NoticeEvent:
    return notice(
        kind,
        asked=("A01: Restart the loader on stallion-01", "A02: Re-run the stage load"),
        expires_at="2026-10-23 17:41 UTC",
        **changes,
    )


ALL_KINDS = [
    notice(msg.OPENED),
    approval(msg.APPROVAL_REQUESTED),
    approval(msg.APPROVAL_ESCALATED, reason="Nobody has decided yet; it needs attention."),
    approval(msg.APPROVAL_EXPIRED, reason="Nobody decided before the approval expired"),
    notice(msg.CLOSED, reason="Lock released by the DBA"),
]


# --- The words ---


def test_subjects_say_what_happened_where_and_how_urgent() -> None:
    assert msg.subject(notice(msg.OPENED)) == (
        "[HIGH] Incident opened: Loader stalled on STG_O2C_ORDERS (STALLION_PROD)"
    )
    assert msg.subject(notice(msg.CLOSED, priority="CRITICAL")).startswith(
        "[CRITICAL] Incident closed: "
    )
    assert msg.subject(approval(msg.APPROVAL_REQUESTED)).startswith(
        "[Aegis] Approval needed: Loader stalled"
    )
    assert msg.subject(approval(msg.APPROVAL_ESCALATED)).startswith(
        "[Aegis] Approval still waiting"
    )
    assert msg.subject(approval(msg.APPROVAL_EXPIRED)).startswith("[Aegis] Approval expired")


def test_a_title_with_line_breaks_stays_one_subject_line() -> None:
    subject = msg.subject(notice(title="Loader\r\nBcc: someone@example.com " + "x" * 300))
    assert "\n" not in subject and "\r" not in subject
    assert len(subject) < 200


def test_the_priority_a_box_is_told_about_is_its_floor_and_above() -> None:
    assert msg.allowed_priorities("Critical") == ["CRITICAL"]
    assert msg.allowed_priorities("High") == ["CRITICAL", "HIGH"]
    assert msg.allowed_priorities("Low") == ["CRITICAL", "HIGH", "MEDIUM", "LOW"]
    # A box saved before it had the setting, or with nothing, gets High and above.
    assert msg.allowed_priorities(None) == ["CRITICAL", "HIGH"]
    assert msg.allowed_priorities("nonsense") == ["CRITICAL", "HIGH"]


def test_the_link_uses_the_consoles_hash_route_and_is_left_out_without_a_base_url() -> None:
    assert msg.link_for("https://aegis.example.com", "abc") == (
        "https://aegis.example.com/#/incident/abc"
    )
    assert msg.link_for("https://aegis.example.com/", "abc") == (
        "https://aegis.example.com/#/incident/abc"
    )
    assert msg.link_for("", "abc") is None
    assert msg.link_for("  ", "abc") is None


# --- The Teams card ---


@pytest.mark.parametrize("event", ALL_KINDS, ids=lambda e: e.kind)
def test_every_kind_is_an_adaptive_card_in_the_envelope_teams_accepts(event: NoticeEvent) -> None:
    payload = msg.teams_payload(event, LINK)
    assert payload["type"] == "message"
    (attachment,) = payload["attachments"]
    assert attachment["contentType"] == "application/vnd.microsoft.card.adaptive"
    assert attachment["contentUrl"] is None
    card = attachment["content"]
    assert (card["type"], card["version"]) == ("AdaptiveCard", "1.4")
    title = card["body"][0]["text"]
    assert title.startswith("HIGH - ") and "Loader stalled" in title
    facts = {f["title"]: f["value"] for f in card["body"][1]["facts"]}
    assert facts["Environment"] == "STALLION_PROD"
    assert facts["Fault"] == "Known fault F01 on STG_O2C_ORDERS"
    assert facts["Since"] == "2026-10-23 09:41 UTC"
    assert card["actions"] == [{"type": "Action.OpenUrl", "title": "Open in Aegis", "url": LINK}]
    json.dumps(payload)  # all of it is plain JSON


def test_a_card_without_a_console_address_has_no_action() -> None:
    card = msg.teams_payload(notice(), None)["attachments"][0]["content"]
    assert "actions" not in card


def test_an_approval_card_shows_what_is_asked() -> None:
    card = msg.teams_payload(approval(), LINK)["attachments"][0]["content"]
    texts = [b.get("text", "") for b in card["body"]]
    assert "What is asked" in texts
    assert "- A01: Restart the loader on stallion-01" in texts
    assert "- A02: Re-run the stage load" in texts
    facts = {f["title"]: f["value"] for f in card["body"][1]["facts"]}
    assert facts["Expires"] == "2026-10-23 17:41 UTC"
    # The incident's own summary is there too.
    assert any("extraction delay" in t for t in texts)


def test_the_closing_card_says_why() -> None:
    card = msg.teams_payload(notice(msg.CLOSED, reason="Lock released by the DBA"), LINK)
    texts = [b.get("text", "") for b in card["attachments"][0]["content"]["body"]]
    assert "Lock released by the DBA" in texts


# --- The email ---


@pytest.mark.parametrize("event", ALL_KINDS, ids=lambda e: e.kind)
def test_every_kind_is_an_email_with_text_and_html(event: NoticeEvent) -> None:
    mail = msg.build_email(
        event, LINK, sender="aegis@rite.digital", recipients=["a@x.io", "b@x.io"]
    )
    assert mail["From"] == "aegis@rite.digital"
    assert mail["To"] == "a@x.io, b@x.io"
    assert mail["Subject"] == msg.subject(event)
    text = mail.get_body(preferencelist=("plain",))
    html = mail.get_body(preferencelist=("html",))
    assert text is not None and html is not None
    plain = text.get_content()
    assert "STALLION_PROD" in plain and "F01 on STG_O2C_ORDERS" in plain
    assert "2026-10-23 09:41 UTC" in plain and "extraction delay" in plain
    assert f"Open in Aegis: {LINK}" in plain
    page = html.get_content()
    assert f'href="{LINK}"' in page and "Open in Aegis" in page


def test_an_approval_email_lists_what_is_asked() -> None:
    plain = msg.email_text(approval(), LINK)
    assert "What is asked:" in plain and "  - A01: Restart the loader on stallion-01" in plain
    assert "<li>A02: Re-run the stage load</li>" in msg.email_html(approval(), LINK)


def test_the_html_escapes_what_an_incident_says() -> None:
    page = msg.email_html(notice(title="<script>alert(1)</script>", summary="a & b <i>"), LINK)
    assert "<script>" not in page and "&lt;script&gt;" in page
    assert "a &amp; b &lt;i&gt;" in page


def test_an_email_without_a_console_address_has_no_link() -> None:
    assert "Open in Aegis" not in msg.email_text(notice(), None)
    assert "Open in Aegis" not in msg.email_html(notice(), None)


def test_to_addresses_are_a_list_or_comma_separated_and_bad_ones_are_dropped() -> None:
    assert msg.valid_recipients(["a@x.io", " b@x.io "]) == ["a@x.io", "b@x.io"]
    assert msg.valid_recipients("a@x.io, b@x.io,,") == ["a@x.io", "b@x.io"]
    assert msg.valid_recipients(["not-an-address", "a@x.io", "x@y@z", "a b@x.io"]) == ["a@x.io"]
    assert msg.valid_recipients(None) == []


# --- Secrets never show ---


def test_safe_text_removes_addresses_and_secret_values() -> None:
    text = f"POST {WEBHOOK} failed; password hunter2-secret was refused\n(twice)"
    cleaned = safe_text(text, ["hunter2-secret", "ab"])
    assert "SECRET-TOKEN" not in cleaned and "hooks.example.com" not in cleaned
    assert "hunter2-secret" not in cleaned
    assert "\n" not in cleaned and "<address>" in cleaned and "***" in cleaned


# --- Teams sender ---


def teams(handler: Any) -> TeamsSender:
    return TeamsSender(transport=httpx.MockTransport(handler), resolve=lambda host: None)


async def test_the_card_is_posted_as_json_to_the_webhook() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(202)

    payload = msg.teams_payload(notice(), LINK)
    await teams(handler).post(WEBHOOK, payload)
    (request,) = seen
    assert str(request.url) == WEBHOOK and request.method == "POST"
    assert json.loads(request.content) == payload


@pytest.mark.parametrize("status", [200, 201, 202])
async def test_any_2xx_is_delivered(status: int) -> None:
    await teams(lambda r: httpx.Response(status)).post(WEBHOOK, msg.connection_test_card())


@pytest.mark.parametrize("status", [301, 400, 429, 500, 503])
async def test_an_answer_that_isnt_2xx_is_a_failure_that_hides_the_address(status: int) -> None:
    with pytest.raises(DeliveryError) as raised:
        await teams(lambda r: httpx.Response(status)).post(WEBHOOK, {})
    assert f"HTTP {status}" in str(raised.value)
    assert "SECRET-TOKEN" not in str(raised.value) and "hooks.example" not in str(raised.value)


async def test_the_webhook_must_be_https_and_nothing_is_sent_otherwise() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200)

    for webhook in ("http://hooks.example.com/x-SECRET-TOKEN-123", "ftp://hooks.example.com/x", ""):
        with pytest.raises(DeliveryError) as raised:
            await teams(handler).post(webhook, {})
        assert "SECRET-TOKEN" not in str(raised.value)
    assert calls == []


async def test_the_address_policy_of_the_test_button_applies() -> None:
    sender = TeamsSender(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    for webhook in (
        "https://169.254.169.254/latest/token",  # cloud metadata
        "https://metadata.google.internal/hook",
        "https://user:pw@hooks.example.com/x",  # credentials in the address
    ):
        with pytest.raises(DeliveryError):
            await sender.post(webhook, {})
    # A name that resolves somewhere refused is refused too.
    refusing = TeamsSender(
        transport=httpx.MockTransport(lambda r: httpx.Response(200)),
        resolve=lambda host: f"{host} resolves to 169.254.1.1: not allowed",
    )
    with pytest.raises(DeliveryError) as raised:
        await refusing.post(WEBHOOK, {})
    assert "SECRET-TOKEN" not in str(raised.value)


async def test_a_connection_failure_or_timeout_is_a_plain_sentence() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"no route to {request.url}")

    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout(f"timed out on {request.url}")

    with pytest.raises(DeliveryError) as refused:
        await teams(refuse).post(WEBHOOK, {})
    with pytest.raises(DeliveryError) as timed_out:
        await teams(slow).post(WEBHOOK, {})
    assert "ConnectError" in str(refused.value) and "within 10 s" in str(timed_out.value)
    for error in (refused.value, timed_out.value):
        assert "SECRET-TOKEN" not in str(error) and "hooks.example" not in str(error)


# --- SMTP sender ---


class FakeSMTP:
    """Stands in for smtplib.SMTP and SMTP_SSL: records what the sender does."""

    log: list[tuple[Any, ...]] = []
    fail_login = False
    refuse_recipients = False
    kind = "SMTP"

    def __init__(self, host: str, port: int, **kwargs: Any) -> None:
        FakeSMTP.log.append((self.kind, host, port, kwargs.get("timeout")))

    def __enter__(self) -> "FakeSMTP":
        return self

    def __exit__(self, *exc: object) -> None:
        FakeSMTP.log.append(("quit",))

    def ehlo(self) -> None:
        FakeSMTP.log.append(("ehlo",))

    def starttls(self, context: Any = None) -> None:
        FakeSMTP.log.append(("starttls", context is not None))

    def login(self, user: str, password: str) -> None:
        FakeSMTP.log.append(("login", user, password))
        if FakeSMTP.fail_login:
            raise smtplib.SMTPAuthenticationError(535, f"bad credentials for {password}".encode())

    def send_message(self, message: EmailMessage, from_addr: str, to_addrs: list[str]) -> None:
        if FakeSMTP.refuse_recipients:
            raise smtplib.SMTPRecipientsRefused(dict.fromkeys(to_addrs, (550, b"no")))
        FakeSMTP.log.append(("send", from_addr, to_addrs, message["Subject"]))


class FakeSMTPSSL(FakeSMTP):
    kind = "SMTP_SSL"


@pytest.fixture
def smtp(monkeypatch: pytest.MonkeyPatch) -> type[FakeSMTP]:
    FakeSMTP.log = []
    FakeSMTP.fail_login = False
    FakeSMTP.refuse_recipients = False
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTPSSL)
    return FakeSMTP


def box_values(**changes: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "host": "smtp.example.com",
        "port": 587,
        "security": "STARTTLS",
        "sender": "aegis@rite.digital",
        "recipients": ["ops@rite.digital", "oncall@rite.digital"],
    }
    return values | changes


def mailer() -> EmailSender:
    return EmailSender(resolve=lambda host: None)


async def send_one(values: dict[str, Any], secrets: dict[str, str] | None = None) -> None:
    settings = SmtpSettings.of(values, secrets or {})
    mail = msg.build_email(notice(), LINK, sender=settings.sender, recipients=settings.recipients)
    await mailer().send(settings, mail)


async def test_starttls_secures_the_connection_before_anything_is_sent(
    smtp: type[FakeSMTP],
) -> None:
    await send_one(box_values())
    assert smtp.log == [
        ("SMTP", "smtp.example.com", 587, 15.0),
        ("ehlo",),
        ("starttls", True),
        ("ehlo",),
        (
            "send",
            "aegis@rite.digital",
            ["ops@rite.digital", "oncall@rite.digital"],
            "[HIGH] Incident opened: Loader stalled on STG_O2C_ORDERS (STALLION_PROD)",
        ),
        ("quit",),
    ]


async def test_tls_connects_secured_from_the_start(smtp: type[FakeSMTP]) -> None:
    await send_one(box_values(security="TLS", port=465))
    kinds = [entry[0] for entry in smtp.log]
    assert kinds == ["SMTP_SSL", "send", "quit"]
    assert smtp.log[0][1:3] == ("smtp.example.com", 465)


async def test_none_sends_in_the_clear_and_signs_in_only_with_user_and_password(
    smtp: type[FakeSMTP],
) -> None:
    await send_one(box_values(security="None", port=25))
    assert [entry[0] for entry in smtp.log] == ["SMTP", "send", "quit"]
    smtp.log.clear()
    await send_one(box_values(security="None", username="svc"))  # a user but no password
    assert "login" not in [entry[0] for entry in smtp.log]
    smtp.log.clear()
    await send_one(box_values(username="svc"), {"password": "pw-1234"})
    assert ("login", "svc", "pw-1234") in smtp.log
    assert [entry[0] for entry in smtp.log].index("login") > [e[0] for e in smtp.log].index(
        "starttls"
    )


async def test_a_refused_sign_in_is_reported_without_the_password(smtp: type[FakeSMTP]) -> None:
    smtp.fail_login = True
    with pytest.raises(DeliveryError) as raised:
        await send_one(box_values(username="svc"), {"password": SMTP_LOGIN})
    assert "user name or password" in str(raised.value)
    assert SMTP_LOGIN not in str(raised.value)


async def test_refused_recipients_and_unreachable_servers_are_plain_sentences(
    smtp: type[FakeSMTP], monkeypatch: pytest.MonkeyPatch
) -> None:
    smtp.refuse_recipients = True
    with pytest.raises(DeliveryError, match="To addresses"):
        await send_one(box_values())

    def unreachable(host: str, port: int, **kwargs: Any) -> None:
        raise ConnectionRefusedError(111, "Connection refused")

    monkeypatch.setattr(smtplib, "SMTP", unreachable)
    with pytest.raises(DeliveryError, match="Couldn't connect: Connection refused"):
        await send_one(box_values())


def test_a_box_missing_its_settings_is_a_clear_failure() -> None:
    for changes, words in (
        ({"recipients": []}, "To address"),
        ({"recipients": ["nobody"]}, "To address"),
        ({"sender": ""}, "From address"),
        ({"host": ""}, "SMTP host"),
    ):
        with pytest.raises(DeliveryError, match=words):
            SmtpSettings.of(box_values(**changes), {})


async def test_the_address_policy_applies_to_the_smtp_host(smtp: type[FakeSMTP]) -> None:
    refusing = EmailSender(resolve=lambda host: f"{host}: Aegis doesn't connect to that address")
    settings = SmtpSettings.of(box_values(host="169.254.169.254"), {})
    with pytest.raises(DeliveryError):
        await refusing.send(settings, msg.build_test_email(sender="a@x.io", recipients=["b@x.io"]))
    assert smtp.log == []


# --- The Test button ---


def make_tester(handler: Any = None) -> ConnectionTester:
    return ConnectionTester(
        transport=httpx.MockTransport(handler or (lambda r: httpx.Response(202))),
        resolve=lambda host: None,
        tcp=_banner,
    )


async def _banner(host: str, port: int) -> bytes:
    return b"220 smtp.example.com ESMTP"


async def test_the_teams_test_posts_a_card_and_says_why_when_refused() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(202)

    result = await make_tester(handler).test("teams", {}, {"webhook": WEBHOOK})
    assert result.ok and result.detail == "Test card posted"
    assert seen[0]["attachments"][0]["contentType"] == "application/vnd.microsoft.card.adaptive"
    refused = await make_tester(lambda r: httpx.Response(400)).test(
        "teams", {}, {"webhook": WEBHOOK}
    )
    assert not refused.ok and "HTTP 400" in refused.detail
    plain = await make_tester().test("teams", {}, {"webhook": "http://hooks.example.com/x"})
    assert not plain.ok and "https://" in plain.detail


async def test_the_email_test_really_sends_a_message_to_the_recipients(
    smtp: type[FakeSMTP],
) -> None:
    result = await make_tester().test(
        "email", box_values(username="svc"), {"password": SMTP_LOGIN}
    )
    assert result.ok
    assert "ops@rite.digital, oncall@rite.digital" in result.detail
    assert "signed in as svc" in result.detail and SMTP_LOGIN not in result.detail
    sent = [entry for entry in smtp.log if entry[0] == "send"]
    assert sent == [
        (
            "send",
            "aegis@rite.digital",
            ["ops@rite.digital", "oncall@rite.digital"],
            "[Aegis] Connection test",
        )
    ]
    assert ("login", "svc", SMTP_LOGIN) in smtp.log


async def test_the_email_test_says_why_it_failed(smtp: type[FakeSMTP]) -> None:
    smtp.fail_login = True
    result = await make_tester().test(
        "email", box_values(username="svc"), {"password": SMTP_LOGIN}
    )
    assert not result.ok and "user name or password" in result.detail
    assert SMTP_LOGIN not in result.detail


async def test_the_email_test_without_recipients_only_checks_the_port(
    smtp: type[FakeSMTP],
) -> None:
    result = await make_tester().test("email", box_values(recipients=[]), {})
    assert result.ok and "smtp.example.com:587 is reachable" in result.detail
    assert smtp.log == []


# --- Where it runs ---


def test_the_poller_runs_on_celery_beat_every_15_seconds() -> None:
    import app.tasks.notifications  # noqa: F401  (registers the task)

    assert NOTIFICATIONS_TASK in celery_app.tasks
    schedule = celery_app.conf.beat_schedule["notifications-poll"]
    assert schedule["task"] == NOTIFICATIONS_TASK and schedule["schedule"] == 15.0
    assert schedule["options"]["expires"] < 15


def test_the_email_box_has_a_priority_and_recipients() -> None:
    from app.integrations.types import TYPES, clean_values

    email = TYPES["email"]
    assert email.spec("recipients") is not None and email.spec("recipients").required  # type: ignore[union-attr]
    values, problems = clean_values(email, {"host": "h", "recipients": "a@x.io, b@x.io"})
    assert problems == []
    assert values["min_priority"] == "High" and values["recipients"] == ["a@x.io", "b@x.io"]
    _, bad = clean_values(email, {"min_priority": "Urgent"})
    assert bad


def test_a_component_that_is_down_is_named_by_its_display_name_everywhere() -> None:
    down = notice(
        msg.OPENED,
        title="BidRite Postgres (agents) is down",
        entity="BidRite Postgres (agents)",
        rule_id="U01",
        component_down=True,
        summary="BidRite Postgres (agents) (database, db.example:5432) stopped answering",
    )
    assert msg.subject(down).startswith("[HIGH] Incident opened: BidRite Postgres (agents) is down")
    assert ("Component", "BidRite Postgres (agents)") in msg._facts(down)
    assert not any("map-" in value for _, value in msg._facts(down))
    assert ("Fault", "Known fault F01 on STG_O2C_ORDERS") in msg._facts(notice(msg.OPENED))
    assert ("Fault", "Unknown fault on ritesync-loader") in msg._facts(
        notice(msg.OPENED, rule_id="U01", entity="ritesync-loader")
    )
