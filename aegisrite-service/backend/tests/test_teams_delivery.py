"""Teams delivery (Aegis v2 refinement). The live test run could not reach Teams: the local mock
is plain http and Aegis posts to https:// webhooks only, with certificate checking.

There is no Aegis setting for an extra CA bundle, and none is added: certificate checking stays
as it is. What exists is httpx's own, process-wide `SSL_CERT_FILE`, which a deployment behind an
internal CA can set and which these tests use:

  * `TeamsSender` against an in-process HTTPS server whose certificate is signed by a CA made for
    the test, trusted through `SSL_CERT_FILE` only for the test (and refused without it), and the
    Notifier delivering every kind of message through it end to end;
  * `TeamsSender` against a mocked transport, asserting the exact request (method, address,
    headers) and the exact Adaptive Card for every kind of notification.

Nothing is sent to a real Teams or Outlook address. The HTTPS tests need a database for the
Notifier ones only (skipped without TEST_DATABASE_URL, run in CI).
"""

import asyncio
import http.server
import ipaddress
import json
import ssl
import threading
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.notifications import message as msg
from app.notifications.message import CARD_SCHEMA, CARD_TYPE, NoticeEvent
from app.notifications.poller import Notifier
from app.notifications.senders import DeliveryError, EmailSender, TeamsSender
from tests.test_notification_poller import (
    CONSOLE,
    SECRET_BOX,
    add_event,
    deliveries,
    open_incident,
    save_map,
    teams_box,
)

WEBHOOK = "https://hooks.example.com/workflows/SECRET-TOKEN-123"
LINK = "https://aegis.example.com/#/incident/7d4f"
AT = datetime(2026, 10, 30, 9, 41, tzinfo=UTC)
SINCE = "2026-10-30 09:41 UTC"
Factory = async_sessionmaker[AsyncSession]


# --- The exact card, for every kind -----------------------------------------------------------


def notice(kind: str, **changes: Any) -> NoticeEvent:
    fields: dict[str, Any] = {
        "event_id": "e1",
        "incident_id": "7d4f",
        "kind": kind,
        "product": "RITESYNC",
        "environment": "LOCAL_STACK",
        "priority": "HIGH",
        "title": "Loader stalled on STG_O2C_ORDERS",
        "entity": "STG_O2C_ORDERS",
        "rule_id": "F01",
        "summary": "RiteSync extraction delay on stage table STG_O2C_ORDERS",
        "occurred_at": AT,
    }
    return NoticeEvent(**(fields | changes))


# kind -> (the notice's own fields, the headline, the lines under the facts)
CASES: dict[str, tuple[dict[str, Any], str, list[str]]] = {
    msg.OPENED: ({}, "Incident opened", []),
    msg.CLOSED: ({"reason": "The lock was released"}, "Incident closed", ["The lock was released"]),
    msg.APPROVAL_REQUESTED: (
        {
            "asked": ("A01: Restart the loader on stallion-01",),
            "expires_at": "2026-10-30 13:41 UTC",
        },
        "Approval needed",
        [],
    ),
    msg.APPROVAL_ESCALATED: (
        {"reason": "Nobody has decided yet; it needs attention."},
        "Approval still waiting",
        ["Nobody has decided yet; it needs attention."],
    ),
    msg.APPROVAL_EXPIRED: (
        {"reason": "Nobody decided before it expired."},
        "Approval expired",
        ["Nobody decided before it expired."],
    ),
    msg.CODE_FIX_NEEDED: (
        {"reason": "The query selects a column the table does not have."},
        "Code change needed",
        ["The query selects a column the table does not have."],
    ),
    msg.CODE_FIX_QUESTION: (
        {"reason": "Which command runs the tests of this repository?"},
        "The coding agent needs an answer",
        ["Which command runs the tests of this repository?"],
    ),
    msg.CODE_FIX_REVIEW: (
        {"reason": "The pull request is open and its checks passed."},
        "PR ready for review",
        ["The pull request is open and its checks passed."],
    ),
    msg.CODE_FIX_FAILED: (
        {"reason": "The change could not be made within three rounds."},
        "The code fix did not complete",
        ["The change could not be made within three rounds."],
    ),
    msg.ENVIRONMENT_ISSUE: (
        {"reason": "Pre QA found: the STG database refuses the runner. Suggested fix: allow it."},
        "Environment issue found by Pre QA",
        ["Pre QA found: the STG database refuses the runner. Suggested fix: allow it."],
    ),
    msg.WATCH_CLOSED: (
        {"reason": "The error did not come back during the watch."},
        "Watch closed, the error did not come back",
        ["The error did not come back during the watch."],
    ),
    msg.WATCH_REOPENED: (
        {"reason": "The error came back during Oversight's watch of the deployed fix."},
        "The error came back",
        ["The error came back during Oversight's watch of the deployed fix."],
    ),
    msg.VERIFY_FAILED: (
        {
            "reason": "Aegis has sent it back to Diagnose to look again. "
            "Failed: The rule fired again on STG once after the action."
        },
        "The fix did not work",
        [
            "Aegis has sent it back to Diagnose to look again. "
            "Failed: The rule fired again on STG once after the action."
        ],
    ),
    msg.FIX_RECORD_PENDING: (
        {
            "reason": "Verify drafted a fix record: Loader stalled. "
            "Approve it to add it to the knowledge base, or reject it."
        },
        "Fix record waiting for approval",
        [
            "Verify drafted a fix record: Loader stalled. "
            "Approve it to add it to the knowledge base, or reject it."
        ],
    ),
    msg.OVERSIGHT_SERIOUS: (
        {
            "summary": "Oversight's review of Planning's plan: serious",
            "reason": "The plan targets GL_JE_LINES but every line is about PO_LINES_ALL.",
        },
        "Oversight flagged a serious problem",
        [
            "Oversight's review of Planning's plan: serious",
            "The plan targets GL_JE_LINES but every line is about PO_LINES_ALL.",
        ],
    ),
}


def expected_card(kind: str, *, link: str | None) -> dict[str, Any]:
    """The card written out by hand, so a change to how it is built shows up here."""
    fields, headline, lines = CASES[kind]
    facts = [
        {"title": "Product", "value": "RITESYNC"},
        {"title": "Environment", "value": "LOCAL_STACK"},
        {"title": "Priority", "value": "High"},
        {"title": "Fault", "value": "Known fault F01 on STG_O2C_ORDERS"},
        {"title": "Since", "value": SINCE},
    ]
    if kind == msg.APPROVAL_REQUESTED:
        facts.append({"title": "Expires", "value": "2026-10-30 13:41 UTC"})
    body: list[dict[str, Any]] = [
        {
            "type": "TextBlock",
            "text": f"HIGH - {headline}: Loader stalled on STG_O2C_ORDERS",
            "weight": "Bolder",
            "size": "Medium",
            "wrap": True,
            "color": "Attention",
        },
        {"type": "FactSet", "facts": facts},
    ]
    summary = fields.get("summary", "RiteSync extraction delay on stage table STG_O2C_ORDERS")
    body.append({"type": "TextBlock", "text": summary, "wrap": True})
    body += [{"type": "TextBlock", "text": line, "wrap": True} for line in lines if line != summary]
    if fields.get("asked"):
        body.append({"type": "TextBlock", "text": "What is asked", "weight": "Bolder"})
        body += [
            {"type": "TextBlock", "text": f"- {step}", "wrap": True, "spacing": "None"}
            for step in fields["asked"]
        ]
    card: dict[str, Any] = {
        "type": "AdaptiveCard",
        "$schema": CARD_SCHEMA,
        "version": "1.4",
        "body": body,
    }
    if link:
        label = "Confirm resolved in Aegis" if kind == msg.ENVIRONMENT_ISSUE else "Open in Aegis"
        card["actions"] = [{"type": "Action.OpenUrl", "title": label, "url": link}]
    return {
        "type": "message",
        "attachments": [{"contentType": CARD_TYPE, "contentUrl": None, "content": card}],
    }


def test_the_cases_cover_every_kind() -> None:
    assert set(CASES) == set(msg.KINDS)


class Recorder:
    """A MockTransport handler that keeps every request whole."""

    def __init__(self, status: int = 202) -> None:
        self.requests: list[httpx.Request] = []
        self.status = status

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.status)


def sender(recorder: Recorder) -> TeamsSender:
    return TeamsSender(transport=httpx.MockTransport(recorder), resolve=lambda host: None)


@pytest.mark.parametrize("kind", msg.KINDS)
async def test_each_kind_posts_the_exact_card_with_the_exact_request(kind: str) -> None:
    fields, _headline, _lines = CASES[kind]
    link = None if kind == msg.OVERSIGHT_SERIOUS else LINK
    event = notice(kind, **fields)
    recorder = Recorder()

    await sender(recorder).post(WEBHOOK, msg.teams_payload(event, link))

    (request,) = recorder.requests
    assert request.method == "POST"
    assert str(request.url) == WEBHOOK
    assert request.headers["content-type"] == "application/json"
    assert int(request.headers["content-length"]) == len(request.content)
    assert request.headers["host"] == "hooks.example.com"
    # The address is the credential: nothing else is sent as one.
    assert "authorization" not in request.headers and "cookie" not in request.headers
    assert json.loads(request.content) == expected_card(kind, link=link)


@pytest.mark.parametrize(
    ("priority", "colour"), [("CRITICAL", "Attention"), ("MEDIUM", "Warning"), ("LOW", None)]
)
def test_the_first_line_is_coloured_by_priority(priority: str, colour: str | None) -> None:
    card = msg.teams_payload(notice(msg.OPENED, priority=priority), LINK)
    title = card["attachments"][0]["content"]["body"][0]
    assert title["text"].startswith(f"{priority} - Incident opened")
    assert title.get("color") == colour


async def test_the_test_button_card_is_the_exact_connection_test() -> None:
    recorder = Recorder()
    await sender(recorder).post(WEBHOOK, msg.connection_test_card())
    (request,) = recorder.requests
    card = json.loads(request.content)["attachments"][0]["content"]
    assert [b["text"] for b in card["body"]] == [
        "Aegis connection test",
        "This channel will receive Aegis incident and approval alerts.",
    ]
    assert card["version"] == "1.4" and card["$schema"] == CARD_SCHEMA


@pytest.mark.parametrize("status", [200, 201, 202, 204])
async def test_any_2xx_answer_is_delivery(status: int) -> None:
    await sender(Recorder(status)).post(WEBHOOK, msg.connection_test_card())


@pytest.mark.parametrize("status", [301, 302, 400, 401, 404, 429, 500, 503])
async def test_anything_else_is_a_refusal_that_names_the_status_and_not_the_address(
    status: int,
) -> None:
    with pytest.raises(DeliveryError) as raised:
        await sender(Recorder(status)).post(WEBHOOK, msg.connection_test_card())
    assert str(raised.value) == f"Teams refused the card (HTTP {status})"
    assert "SECRET-TOKEN" not in str(raised.value)


async def test_an_address_that_is_not_https_is_refused_before_anything_is_sent() -> None:
    recorder = Recorder()
    for address in ("http://hooks.example.com/x", "", "ftp://hooks.example.com/x"):
        with pytest.raises(DeliveryError):
            await sender(recorder).post(address, msg.connection_test_card())
    assert recorder.requests == []


# --- Real TLS, with a CA made for the test ----------------------------------------------------


def _key() -> ec.EllipticCurvePrivateKey:
    return ec.generate_private_key(ec.SECP256R1())


def _name(common: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common)])


def make_certificates(folder: Path) -> tuple[Path, Path, Path]:
    """A throwaway CA, and a server certificate for 127.0.0.1 signed by it: (ca, cert, key)."""
    now = datetime.now(UTC)
    ca_key, leaf_key = _key(), _key()
    ca = (
        x509.CertificateBuilder()
        .subject_name(_name("Aegis test CA"))
        .issuer_name(_name("Aegis test CA"))
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                key_cert_sign=True,
                crl_sign=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(ca_key, hashes.SHA256())
    )
    leaf = (
        x509.CertificateBuilder()
        .subject_name(_name("127.0.0.1"))
        .issuer_name(ca.subject)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    ca_path, cert_path, key_path = (folder / n for n in ("ca.pem", "cert.pem", "key.pem"))
    ca_path.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    cert_path.write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        leaf_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return ca_path, cert_path, key_path


class Receiver:
    """An HTTPS webhook on 127.0.0.1 that keeps what it was sent and answers 202."""

    def __init__(self, cert: Path, key: Path) -> None:
        self.posts: list[tuple[str, dict[str, str], dict[str, Any]]] = []
        posts = self.posts

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("content-length", "0"))
                body = json.loads(self.rfile.read(length))
                posts.append((self.path, {k.lower(): v for k, v in self.headers.items()}, body))
                self.send_response(202)
                self.send_header("content-length", "0")
                self.end_headers()

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - the base's name
                return

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"https://127.0.0.1:{self.server.server_address[1]}/webhook/SECRET-TOKEN-123"

    def __enter__(self) -> "Receiver":
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


@pytest.fixture
def https_receiver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[Receiver, Path]]:
    """The receiver, and the CA file that vouches for it. Loopback is allowed for the test the way
    .env's INTEGRATION_HTTP_ALLOWED_HOSTS allows it; nothing else about checking is changed."""
    ca, cert, key = make_certificates(tmp_path)
    monkeypatch.setattr(settings, "integration_http_allowed_hosts", "127.0.0.1")
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    with Receiver(cert, key) as receiver:
        yield receiver, ca


def over_tls() -> TeamsSender:
    # No transport: the sender's own httpx client, with its own certificate checking. Only the DNS
    # step is stood in for (the address is a literal one).
    return TeamsSender(resolve=lambda host: None, timeout=10.0)


async def test_a_certificate_from_an_untrusted_ca_is_refused_and_nothing_is_delivered(
    https_receiver: tuple[Receiver, Path],
) -> None:
    receiver, _ca = https_receiver
    with pytest.raises(DeliveryError) as raised:
        await over_tls().post(receiver.url, msg.connection_test_card())
    assert str(raised.value) == "Couldn't reach Teams (ConnectError)"
    assert "SECRET-TOKEN" not in str(raised.value)
    assert receiver.posts == []


async def test_the_card_arrives_over_verified_tls_when_the_ca_is_trusted(
    https_receiver: tuple[Receiver, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    receiver, ca = https_receiver
    monkeypatch.setenv("SSL_CERT_FILE", str(ca))
    card = msg.teams_payload(notice(msg.VERIFY_FAILED, **CASES[msg.VERIFY_FAILED][0]), LINK)

    await over_tls().post(receiver.url, card)

    ((path, headers, body),) = receiver.posts
    assert path == "/webhook/SECRET-TOKEN-123"
    assert headers["content-type"] == "application/json"
    assert "authorization" not in headers
    assert body == expected_card(msg.VERIFY_FAILED, link=LINK)


async def test_the_notifier_delivers_every_kind_to_an_https_webhook(
    session_factory: Factory,
    seeded_catalog: None,
    https_receiver: tuple[Receiver, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    receiver, ca = https_receiver
    monkeypatch.setenv("SSL_CERT_FILE", str(ca))
    await save_map(
        session_factory,
        [teams_box(min_priority="Low")],
        secrets={"teams-1": {"webhook": receiver.url}},
    )
    incident_id = await open_incident(session_factory, priority="HIGH")
    approval = {
        "approval_id": str(uuid.uuid4()),
        "action_code": "A01",
        "plan": [{"code": "A01", "preview": "Restart the loader on stallion-01"}],
    }
    await add_event(session_factory, incident_id, "APPROVAL_REQUESTED", approval)
    await add_event(session_factory, incident_id, "APPROVAL_ESCALATED", approval)
    await add_event(
        session_factory, incident_id, "APPROVAL_EXPIRED", {**approval, "reason": "Too late"}
    )
    await add_event(
        session_factory, incident_id, "CODE_CHANGE_NEEDED", {"code_change": "Fix the query"}
    )
    await add_event(
        session_factory,
        incident_id,
        "VERIFY_RETRY",
        {"checks": [{"status": "failed", "detail": "The rule fired again"}]},
    )
    await add_event(session_factory, incident_id, "FIX_RECORD_DRAFTED", {"title": "Loader fix"})

    def notifier() -> Notifier:
        return Notifier(
            session_factory,
            secrets=lambda: SECRET_BOX,
            teams=over_tls(),
            email=EmailSender(resolve=lambda host: None),
            console_base_url=CONSOLE,
        )

    # The close follows the opening, in a pass of its own.
    await asyncio.wait_for(notifier().run_pass(), 60)
    await add_event(
        session_factory,
        incident_id,
        "CLOSED",
        {"close_reason": "closed_by_user", "reason": "The test is over"},
    )
    await asyncio.wait_for(notifier().run_pass(), 60)

    rows = await deliveries(session_factory)
    assert {r.kind for r in rows} == {
        msg.OPENED,
        msg.APPROVAL_REQUESTED,
        msg.APPROVAL_ESCALATED,
        msg.APPROVAL_EXPIRED,
        msg.CODE_FIX_NEEDED,
        msg.VERIFY_FAILED,
        msg.FIX_RECORD_PENDING,
        msg.CLOSED,
    }
    assert all(r.status == "sent" and r.attempts == 1 and r.channel == "teams" for r in rows)
    assert len(receiver.posts) == len(rows)
    for _path, headers, body in receiver.posts:
        assert headers["content-type"] == "application/json"
        (attachment,) = body["attachments"]
        assert attachment["contentType"] == CARD_TYPE
        card = attachment["content"]
        assert card["type"] == "AdaptiveCard" and card["version"] == "1.4"
        assert card["actions"][0]["url"] == f"{CONSOLE}/#/incident/{incident_id}"
    titles = [p[2]["attachments"][0]["content"]["body"][0]["text"] for p in receiver.posts]
    assert any("The fix did not work" in t for t in titles)
    assert any("Code change needed" in t for t in titles)
    assert any("Fix record waiting for approval" in t for t in titles)
