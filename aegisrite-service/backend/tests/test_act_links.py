"""Acting from a Teams card or an email: the signed action links (app.notifications.actlinks,
app.api.v1.act).

The token: tampering, expiry, a token of another kind, the key. The cards and emails: which
messages carry which buttons. The page's two calls against PostgreSQL: resolving never acts,
confirming runs the console's own endpoint as the signed-in person (role, recent sign-in, the
second-person rule), a link works once, and a refusal gives the link back.

Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

import json
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.v1.act import get_act_signer
from app.core.config import settings
from app.executor.signing import ISSUER, LocalKeySigner, action_token
from app.main import app
from app.models.act_link import ActLink
from app.models.approval import Approval
from app.models.audit import AuditBlock
from app.notifications import actlinks
from app.notifications import message as msg
from app.notifications.actlinks import ActLinkError
from app.notifications.message import NoticeEvent
from app.notifications.poller import Notifier
from app.notifications.senders import EmailSender, TeamsSender
from tests.helpers import auth_headers
from tests.incident_helpers import raise_incident, timeline_types
from tests.mock_product import make_signer
from tests.sdlc_s8_helpers import (  # noqa: F401  (the fixtures)
    WORK_ITEM_ID,
    FakeService,
    add_work_item,
    fake_service,
    service_client,
)
from tests.test_approve_and_run import (  # noqa: F401  (the fixtures)
    RAISED_BY,
    awaiting_approval,
    make_executor,
    signalled,
)
from tests.test_notification_poller import (  # noqa: F401  (the fixtures)
    CONSOLE,
    SECRET_BOX,
    Webhooks,
    add_event,
    open_incident,
    requested,
    save_map,
    teams_box,
    webhooks,
)

Rows = async_sessionmaker[AsyncSession]
NOW = datetime(2026, 11, 12, 9, 0, tzinfo=UTC)
INCIDENT = str(uuid.uuid4())
WI = f"/v1/work-items/{WORK_ITEM_ID}"
QUESTION_ID = str(uuid.uuid4())
REASON = "Checked the table, safe to run"
DB = pytest.mark.usefixtures("seeded_catalog")


@pytest.fixture
def signer() -> Iterator[LocalKeySigner]:
    """The key links are signed and checked with: the one the page's endpoints use too."""
    key = make_signer("act-test-1")
    app.dependency_overrides[get_act_signer] = lambda: key
    try:
        yield key
    finally:
        app.dependency_overrides.pop(get_act_signer, None)


def claims_for(**changes: Any) -> dict[str, Any]:
    base = {
        "iss": ISSUER,
        "aud": actlinks.AUDIENCE,
        "act": actlinks.APPROVAL_APPROVE,
        "sub": str(uuid.uuid4()),
        "inc": INCIDENT,
        "via": "teams",
        "jti": uuid.uuid4().hex,
        "iat": int(NOW.timestamp()),
        "exp": int(NOW.timestamp()) + 1800,
    }
    return base | changes


def read_at(token: str, key: LocalKeySigner, *, at: datetime = NOW) -> actlinks.ActClaims:
    return actlinks.read(token, key, now=at.timestamp())


def refused(token: str, key: LocalKeySigner, code: str, *, at: datetime = NOW) -> None:
    with pytest.raises(ActLinkError) as error:
        read_at(token, key, at=at)
    assert error.value.code == code


# --- the token ---


def test_a_good_token_reads_back_what_it_says() -> None:
    key = make_signer("act-test-1")
    claims = claims_for(act=actlinks.ENVIRONMENT_RESOLVED, via="email")
    read = read_at(key.sign(claims), key)
    assert (read.action, read.subject, read.incident_id, read.channel) == (
        actlinks.ENVIRONMENT_RESOLVED,
        claims["sub"],
        INCIDENT,
        "email",
    )
    assert read.nonce == claims["jti"]


def test_a_tampered_token_is_refused() -> None:
    key = make_signer("act-test-1")
    head, body, sig = key.sign(claims_for()).split(".")
    # A different claims segment under the old signature: approve turned into a longer expiry.
    other = key.sign(claims_for(exp=int(NOW.timestamp()) + 99999)).split(".")[1]
    refused(f"{head}.{other}.{sig}", key, "ACT_LINK_INVALID")
    flipped = ("A" if sig[0] != "A" else "B") + sig[1:]
    refused(f"{head}.{body}.{flipped}", key, "ACT_LINK_INVALID")
    refused(f"{head}.{body}", key, "ACT_LINK_INVALID")
    refused("", key, "ACT_LINK_INVALID")
    refused("not-a-token", key, "ACT_LINK_INVALID")
    refused("a." * 2000 + "b", key, "ACT_LINK_INVALID")


def test_a_token_signed_with_another_key_is_refused() -> None:
    ours, theirs = make_signer("act-test-1"), make_signer("act-test-1")  # same kid, other key
    refused(theirs.sign(claims_for()), ours, "ACT_LINK_INVALID")


def test_an_expired_token_is_refused_after_thirty_minutes() -> None:
    key = make_signer("act-test-1")
    token = key.sign(claims_for())
    read_at(token, key, at=NOW + timedelta(minutes=29))
    refused(token, key, "ACT_LINK_EXPIRED", at=NOW + timedelta(minutes=30))


def test_another_kind_of_token_is_not_an_action_link() -> None:
    key = make_signer("act-test-1")
    # The executor's own token, same key and issuer: its audience is the product.
    executor = action_token(
        key,
        product="RITESYNC",
        action_code="A01",
        incident_id=INCIDENT,
        environment="STALLION_PROD",
        entity="STG",
        approval_id=None,
    )
    refused(executor.token, key, "ACT_LINK_INVALID", at=datetime.now(UTC))
    refused(key.sign(claims_for(iss="someone")), key, "ACT_LINK_INVALID")
    refused(key.sign(claims_for(act="approval.delete")), key, "ACT_LINK_INVALID")
    refused(key.sign(claims_for(sub="")), key, "ACT_LINK_INVALID")
    refused(key.sign(claims_for(exp="soon")), key, "ACT_LINK_INVALID")
    refused(key.sign(claims_for(exp=True)), key, "ACT_LINK_INVALID")


# --- the cards and emails ---


def notice(kind: str, **changes: Any) -> NoticeEvent:
    fields: dict[str, Any] = {
        "event_id": "e1",
        "incident_id": INCIDENT,
        "kind": kind,
        "product": "RITESYNC",
        "environment": "STALLION_PROD",
        "priority": "HIGH",
        "title": "Loader stalled on STG_O2C_ORDERS",
        "entity": "STG_O2C_ORDERS",
        "rule_id": "F01",
        "summary": "Extraction delay",
        "occurred_at": NOW,
        "approval_id": str(uuid.uuid4()),
    }
    return NoticeEvent(**(fields | changes))


BUTTONS = [("Approve", "https://c.test/#/act/a.b.c"), ("Reject", "https://c.test/#/act/d.e.f")]


def test_a_card_lists_the_action_buttons_before_open_in_aegis() -> None:
    event = notice(msg.APPROVAL_REQUESTED)
    card = msg.teams_payload(event, "https://c.test/#/incident/x", BUTTONS)
    actions = card["attachments"][0]["content"]["actions"]
    assert [(a["type"], a["title"]) for a in actions] == [
        ("Action.OpenUrl", "Approve"),
        ("Action.OpenUrl", "Reject"),
        ("Action.OpenUrl", "Open in Aegis"),
    ]
    assert actions[0]["url"].startswith("https://c.test/#/act/")


def test_a_card_without_buttons_is_as_it_was() -> None:
    card = msg.teams_payload(notice(msg.CLOSED), "https://c.test/#/incident/x")
    assert [a["title"] for a in card["attachments"][0]["content"]["actions"]] == ["Open in Aegis"]
    assert "actions" not in msg.teams_payload(notice(msg.CLOSED), None)["attachments"][0]["content"]


def test_an_email_carries_the_same_links_in_both_parts() -> None:
    event = notice(msg.APPROVAL_REQUESTED)
    mail = msg.build_email(event, None, sender="a@x.test", recipients=["b@x.test"], actions=BUTTONS)
    text = mail.get_body(("plain",))
    html = mail.get_body(("html",))
    assert text is not None and html is not None
    for _title, url in BUTTONS:
        assert url in text.get_content()
        assert url in html.get_content()
    assert "works once" in text.get_content() and "works once" in html.get_content()


def test_only_the_kinds_that_ask_for_a_decision_have_buttons() -> None:
    asked = {
        msg.APPROVAL_REQUESTED: ["approval.approve", "approval.reject"],
        msg.APPROVAL_ESCALATED: ["approval.approve", "approval.reject"],
        msg.CODE_FIX_NEEDED: ["codefix.approve", "codefix.reject"],
        msg.ENVIRONMENT_ISSUE: ["env.resolved"],
        msg.CODE_FIX_QUESTION: ["question.answer"],
    }
    assert {k: [a for a, _ in v] for k, v in actlinks.BUTTONS.items()} == asked
    for kind in (
        msg.OPENED,
        msg.CLOSED,
        msg.APPROVAL_EXPIRED,
        msg.CODE_FIX_REVIEW,
        msg.WATCH_CLOSED,
    ):
        assert kind not in actlinks.BUTTONS


# --- the poller makes the links ---


def notifier_with(factory: Rows, hooks: Webhooks, key: LocalKeySigner) -> Notifier:
    return Notifier(
        factory,
        secrets=lambda: SECRET_BOX,
        teams=TeamsSender(transport=httpx.MockTransport(hooks), resolve=lambda host: None),
        email=EmailSender(resolve=lambda host: None),
        console_base_url=CONSOLE,
        signer=lambda: key,
    )


def card_actions(hooks: Webhooks, title_part: str) -> list[dict[str, str]]:
    [payload] = [
        p
        for _h, p in hooks.posts
        if title_part in p["attachments"][0]["content"]["body"][0]["text"]
    ]
    actions: list[dict[str, str]] = payload["attachments"][0]["content"]["actions"]
    return actions


@DB
async def test_an_approval_card_gets_two_fresh_single_use_links(
    session_factory: Rows, webhooks: Webhooks, signer: LocalKeySigner
) -> None:
    await save_map(session_factory, [teams_box()])
    incident_id = await open_incident(session_factory)
    data = requested()
    await add_event(session_factory, incident_id, "APPROVAL_REQUESTED", data)
    await notifier_with(session_factory, webhooks, signer).run_pass()

    actions = card_actions(webhooks, "Approval needed")
    assert [a["title"] for a in actions] == ["Approve", "Reject", "Open in Aegis"]
    claims = []
    for button in actions[:2]:
        prefix = f"{CONSOLE}/#/act/"
        assert button["url"].startswith(prefix)
        claims.append(actlinks.read(button["url"].removeprefix(prefix), signer))
    assert [c.action for c in claims] == ["approval.approve", "approval.reject"]
    assert {c.subject for c in claims} == {data["approval_id"]}
    assert {c.incident_id for c in claims} == {incident_id}
    assert {c.channel for c in claims} == {"teams"}
    assert claims[0].nonce != claims[1].nonce
    async with session_factory() as session:
        rows = list(await session.scalars(select(ActLink)))
    assert {r.nonce for r in rows} == {c.nonce for c in claims}
    assert all(r.used_at is None for r in rows)


@DB
async def test_a_card_still_goes_out_without_a_signing_key(
    session_factory: Rows, webhooks: Webhooks
) -> None:
    from app.executor.signing import SigningUnavailableError

    def none() -> LocalKeySigner:
        raise SigningUnavailableError("no key")

    await save_map(session_factory, [teams_box()])
    incident_id = await open_incident(session_factory)
    await add_event(session_factory, incident_id, "APPROVAL_REQUESTED", requested())
    sender = notifier_with(session_factory, webhooks, make_signer())
    sender._signer = none  # noqa: SLF001
    await sender.run_pass()
    assert [a["title"] for a in card_actions(webhooks, "Approval needed")] == ["Open in Aegis"]


# --- the page's calls ---


def resolve(client: AsyncClient, token: str, headers: dict[str, str]) -> Any:
    return client.post("/api/v1/act-links:resolve", json={"token": token}, headers=headers)


def confirm(client: AsyncClient, token: str, headers: dict[str, str], **body: Any) -> Any:
    return client.post("/api/v1/act-links:confirm", json={"token": token, **body}, headers=headers)


def code_of(response: Response) -> str:
    return str(response.json()["error"]["code"])


async def link(
    factory: Rows,
    key: LocalKeySigner,
    action: str,
    subject: str,
    incident_id: str,
    *,
    at: datetime | None = None,
) -> str:
    async with factory() as session:
        token = await actlinks.mint(
            session,
            key,
            action=action,
            subject=subject,
            incident_id=incident_id,
            channel="teams",
            now=at,
        )
        await session.commit()
    return token


async def approval_of(factory: Rows, incident_id: str) -> Approval:
    async with factory() as session:
        found = await session.scalar(
            select(Approval).where(Approval.incident_id == uuid.UUID(incident_id))
        )
        assert found is not None
        return found


async def link_row(factory: Rows, token: str, key: LocalKeySigner) -> ActLink:
    nonce = actlinks.read(token, key).nonce
    async with factory() as session:
        row = await session.get(ActLink, nonce)
        assert row is not None
        return row


async def approval_link(
    factory: Rows, key: LocalKeySigner, action: str = "approval.approve"
) -> tuple[str, str, str]:
    incident_id, prepared = await awaiting_approval(factory, make_executor(factory))
    assert prepared.approval is not None
    approval_id = prepared.approval.approval_id
    return await link(factory, key, action, approval_id, incident_id), approval_id, incident_id


@DB
async def test_resolving_says_what_confirming_would_do_and_changes_nothing(
    db_client: AsyncClient, session_factory: Rows, signer: LocalKeySigner, signalled: Any
) -> None:
    token, approval_id, incident_id = await approval_link(session_factory, signer)
    headers = await auth_headers(db_client, "OnCall", email="decider@aegis.test")
    response = await resolve(db_client, token, headers)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert (data["action"], data["tone"], data["channel"]) == (
        "approval.approve",
        "primary",
        "teams",
    )
    assert data["incident"]["id"] == incident_id
    assert data["input"] == {"name": "reason", "label": "Reason", "required": True}
    assert data["lines"] and "A01" in data["lines"][0]
    assert signalled == []
    assert (await approval_of(session_factory, incident_id)).state == "pending"
    assert (await link_row(session_factory, token, signer)).used_at is None
    # Asking twice is fine: only confirming spends the link.
    assert (await resolve(db_client, token, headers)).status_code == 200


@DB
async def test_confirming_approves_as_the_signed_in_person_and_works_once(
    db_client: AsyncClient,
    session_factory: Rows,
    signer: LocalKeySigner,
    signalled: Any,
) -> None:
    token, approval_id, incident_id = await approval_link(session_factory, signer)
    headers = await auth_headers(db_client, "OnCall", email="decider@aegis.test")
    response = await confirm(db_client, token, headers, reason=REASON)
    assert response.status_code == 200, response.text
    done = response.json()["data"]
    assert (done["action"], done["incident_id"], done["settled"]) == (
        "approval.approve",
        incident_id,
        True,
    )
    approval = await approval_of(session_factory, incident_id)
    assert (approval.state, approval.decided_by, approval.decision_reason) == (
        "approved",
        "decider@aegis.test",
        REASON,
    )
    assert [(c[0].split(":", 1)[1], c[1].actor) for c in signalled] == [
        (approval_id, "decider@aegis.test")
    ]
    row = await link_row(session_factory, token, signer)
    assert (row.used_by, row.used_at is not None) == ("decider@aegis.test", True)
    async with session_factory() as session:
        [block] = list(
            await session.scalars(
                select(AuditBlock).where(AuditBlock.event_type == "ACT_LINK_USED")
            )
        )
    assert block.actor == "decider@aegis.test"
    assert block.target_id == incident_id
    assert block.reason is not None and block.reason.startswith("Acted from Teams")
    assert block.payload["nonce"] == row.nonce

    # The same link, again, by anyone: refused, and nothing more is sent.
    again = await confirm(db_client, token, headers, reason=REASON)
    assert (again.status_code, code_of(again)) == (409, "ACT_LINK_USED")
    other = await auth_headers(db_client, "Admin", email="other@aegis.test")
    assert code_of(await confirm(db_client, token, other, reason=REASON)) == "ACT_LINK_USED"
    assert code_of(await resolve(db_client, token, other)) == "ACT_LINK_USED"
    assert len(signalled) == 1


@DB
async def test_rejecting_through_a_link_records_the_reason(
    db_client: AsyncClient, session_factory: Rows, signer: LocalKeySigner, signalled: Any
) -> None:
    token, _, incident_id = await approval_link(session_factory, signer, "approval.reject")
    headers = await auth_headers(db_client, "OnCall", email="decider@aegis.test")
    data = (await resolve(db_client, token, headers)).json()["data"]
    assert data["tone"] == "danger"
    response = await confirm(db_client, token, headers, reason="Wrong table")
    assert response.status_code == 200, response.text
    approval = await approval_of(session_factory, incident_id)
    assert (approval.state, approval.decision_reason) == ("rejected", "Wrong table")


@DB
async def test_the_person_who_raised_the_incident_cannot_decide_and_the_link_survives(
    db_client: AsyncClient, session_factory: Rows, signer: LocalKeySigner, signalled: Any
) -> None:
    token, _, incident_id = await approval_link(session_factory, signer)
    raiser = await auth_headers(db_client, "Operator", email=RAISED_BY)
    refused_resolve = await resolve(db_client, token, raiser)
    assert (refused_resolve.status_code, code_of(refused_resolve)) == (403, "SELF_APPROVAL")
    refused_confirm = await confirm(db_client, token, raiser, reason=REASON)
    assert (refused_confirm.status_code, code_of(refused_confirm)) == (403, "SELF_APPROVAL")
    assert signalled == []
    assert (await link_row(session_factory, token, signer)).used_at is None
    # Someone else can still use it.
    other = await auth_headers(db_client, "Operator", email="someone.else@aegis.test")
    assert (await confirm(db_client, token, other, reason=REASON)).status_code == 200
    assert (await approval_of(session_factory, incident_id)).state == "approved"


@DB
async def test_a_role_that_may_not_decide_is_refused(
    db_client: AsyncClient,
    session_factory: Rows,
    signer: LocalKeySigner,
    signalled: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token, _, incident_id = await approval_link(session_factory, signer)
    monkeypatch.setattr(settings, "approval_roles", "Admin")
    headers = await auth_headers(db_client, "Operator", email="decider@aegis.test")
    for call in (
        resolve(db_client, token, headers),
        confirm(db_client, token, headers, reason=REASON),
    ):
        response = await call
        assert (response.status_code, code_of(response)) == (403, "INSUFFICIENT_PERMISSIONS")
    assert (await approval_of(session_factory, incident_id)).state == "pending"
    assert (await link_row(session_factory, token, signer)).used_at is None


@DB
async def test_confirming_needs_a_recent_sign_in_and_keeps_the_link(
    db_client: AsyncClient, session_factory: Rows, signer: LocalKeySigner, signalled: Any
) -> None:
    token, _, incident_id = await approval_link(session_factory, signer)
    old = await auth_headers(
        db_client,
        "OnCall",
        email="decider@aegis.test",
        auth_time=datetime.now(UTC) - timedelta(hours=3),
    )
    assert (await resolve(db_client, token, old)).status_code == 200  # reading needs none
    response = await confirm(db_client, token, old, reason=REASON)
    assert (response.status_code, code_of(response)) == (401, "STEP_UP_REQUIRED")
    assert (await link_row(session_factory, token, signer)).used_at is None
    fresh = await auth_headers(db_client, "OnCall", email="decider@aegis.test")
    assert (await confirm(db_client, token, fresh, reason=REASON)).status_code == 200


@DB
async def test_signed_out_is_refused_before_the_token_is_looked_at(
    db_client: AsyncClient, session_factory: Rows, signer: LocalKeySigner, signalled: Any
) -> None:
    token, _, _ = await approval_link(session_factory, signer)
    for path in ("resolve", "confirm"):
        response = await db_client.post(f"/api/v1/act-links:{path}", json={"token": token})
        assert (response.status_code, code_of(response)) == (401, "MISSING_CREDENTIALS")
    assert (await link_row(session_factory, token, signer)).used_at is None


@DB
async def test_a_bad_token_an_expired_one_and_one_that_was_never_issued(
    db_client: AsyncClient, session_factory: Rows, signer: LocalKeySigner, signalled: Any
) -> None:
    headers = await auth_headers(db_client, "OnCall", email="decider@aegis.test")
    good, _, _ = await approval_link(session_factory, signer)
    head, body, sig = good.split(".")
    broken = f"{head}.{body}.{sig[::-1]}"
    for tampered in (
        await resolve(db_client, broken, headers),
        await confirm(db_client, broken, headers, reason=REASON),
    ):
        assert (tampered.status_code, code_of(tampered)) == (400, "ACT_LINK_INVALID")
    # Valid signature, but no nonce row (a token the poller never recorded).
    forged = signer.sign(claims_for(inc=str(uuid.uuid4()), exp=int(time.time()) + 600))
    response = await resolve(db_client, forged, headers)
    assert (response.status_code, code_of(response)) == (409, "ACT_LINK_USED")
    response = await confirm(db_client, forged, headers, reason=REASON)
    assert (response.status_code, code_of(response)) == (409, "ACT_LINK_USED")
    # Older than 30 minutes.
    old = await link(
        session_factory,
        signer,
        "approval.approve",
        str(uuid.uuid4()),
        INCIDENT,
        at=datetime.now(UTC) - timedelta(minutes=31),
    )
    for call in (
        resolve(db_client, old, headers),
        confirm(db_client, old, headers, reason=REASON),
    ):
        response = await call
        assert (response.status_code, code_of(response)) == (410, "ACT_LINK_EXPIRED")
    assert signalled == []


@DB
async def test_a_typo_does_not_spend_the_link(
    db_client: AsyncClient, session_factory: Rows, signer: LocalKeySigner, signalled: Any
) -> None:
    token, _, incident_id = await approval_link(session_factory, signer)
    headers = await auth_headers(db_client, "OnCall", email="decider@aegis.test")
    response = await confirm(db_client, token, headers, reason="x")
    assert (response.status_code, code_of(response)) == (422, "ACT_BAD_INPUT")
    assert (await link_row(session_factory, token, signer)).used_at is None
    assert (await confirm(db_client, token, headers, reason=REASON)).status_code == 200


@DB
async def test_an_approval_decided_meanwhile_is_not_waiting(
    db_client: AsyncClient, session_factory: Rows, signer: LocalKeySigner, signalled: Any
) -> None:
    token, _, incident_id = await approval_link(session_factory, signer)
    first = await auth_headers(db_client, "OnCall", email="first@aegis.test")
    assert (await confirm(db_client, token, first, reason=REASON)).status_code == 200
    # Another link to the same approval (the escalation card), after someone decided in the console.
    approval = await approval_of(session_factory, incident_id)
    second_token = await link(
        session_factory, signer, "approval.reject", str(approval.id), incident_id
    )
    second = await auth_headers(db_client, "OnCall", email="second@aegis.test")
    response = await resolve(db_client, second_token, second)
    assert (response.status_code, code_of(response)) == (409, "ACT_NOT_WAITING")
    refused_confirm = await confirm(db_client, second_token, second, reason=REASON)
    assert refused_confirm.status_code == 409
    assert (await link_row(session_factory, second_token, signer)).used_at is None
    assert len(signalled) == 1


# --- Confirm resolved and answering the coding agent ---


async def code_incident(rows: Rows) -> str:
    incident_id, _ = await raise_incident(rows, entity=f"TBL_{uuid.uuid4().hex[:8].upper()}")
    return incident_id


@DB
@pytest.mark.usefixtures("service_client")
async def test_confirm_resolved_through_a_link(
    db_client: AsyncClient,
    session_factory: Rows,
    signer: LocalKeySigner,
    fake_service: FakeService,
) -> None:
    incident_id = await code_incident(session_factory)
    await add_work_item(session_factory, incident_id, status="ENVIRONMENT_ISSUE")
    async with session_factory() as session:
        from app.repositories.incident_event_repo import IncidentTimeline
        from app.schemas.audit import AuditActor

        await IncidentTimeline(session).append(
            uuid.UUID(incident_id),
            "CODE_FIX_ENVIRONMENT_ISSUE",
            actor=AuditActor.system("sdlc"),
            data={"summary": "The staging database is out of disk", "suggested_fix": "Grow it"},
        )
        await session.commit()
    fake_service.reply("POST", f"{WI}/environment-resolved", {"id": WORK_ITEM_ID}, status=202)
    token = await link(session_factory, signer, "env.resolved", incident_id, incident_id)
    headers = await auth_headers(db_client, "Operator", email="ana@aegis.test")
    data = (await resolve(db_client, token, headers)).json()["data"]
    assert data["lines"] == ["The staging database is out of disk", "Grow it"]
    assert data["input"]["required"] is False
    response = await confirm(db_client, token, headers, note="Grew the disk")
    assert response.status_code == 200, response.text
    assert fake_service.sent("POST", f"{WI}/environment-resolved")[0].json == {
        "by": "ana@aegis.test",
        "note": "Grew the disk",
    }
    assert "CODE_FIX_ENVIRONMENT_RESOLVED" in await timeline_types(session_factory, incident_id)
    assert code_of(await confirm(db_client, token, headers)) == "ACT_LINK_USED"


@DB
@pytest.mark.usefixtures("service_client")
async def test_confirm_resolved_is_not_offered_once_the_item_moved_on(
    db_client: AsyncClient, session_factory: Rows, signer: LocalKeySigner
) -> None:
    incident_id = await code_incident(session_factory)
    await add_work_item(session_factory, incident_id, status="CODING")
    token = await link(session_factory, signer, "env.resolved", incident_id, incident_id)
    headers = await auth_headers(db_client, "Operator")
    assert code_of(await resolve(db_client, token, headers)) == "ACT_NOT_WAITING"
    assert (await confirm(db_client, token, headers)).status_code == 409
    assert (await link_row(session_factory, token, signer)).used_at is None


@DB
@pytest.mark.usefixtures("service_client")
async def test_answering_the_coding_agent_through_a_link(
    db_client: AsyncClient,
    session_factory: Rows,
    signer: LocalKeySigner,
    fake_service: FakeService,
) -> None:
    incident_id = await code_incident(session_factory)
    await add_work_item(
        session_factory,
        incident_id,
        status="NEEDS_INFO",
        open_question={"id": QUESTION_ID, "question": "Which table?"},
    )
    fake_service.reply("POST", f"{WI}/answers", {"accepted": True}, status=202)
    token = await link(session_factory, signer, "question.answer", incident_id, incident_id)
    headers = await auth_headers(db_client, "Operator", email="ana@aegis.test")
    data = (await resolve(db_client, token, headers)).json()["data"]
    assert data["lines"] == ["Which table?"]
    assert data["question_id"] == QUESTION_ID
    assert data["input"]["name"] == "text"

    # An empty answer, and an answer to a question the page did not show, spend nothing.
    empty = await confirm(db_client, token, headers, text="  ", question_id=QUESTION_ID)
    assert (empty.status_code, code_of(empty)) == (422, "ACT_BAD_INPUT")
    stale = await confirm(db_client, token, headers, text="STG_O2C", question_id=str(uuid.uuid4()))
    assert (stale.status_code, code_of(stale)) == (409, "QUESTION_CHANGED")
    assert fake_service.sent("POST", f"{WI}/answers") == []
    assert (await link_row(session_factory, token, signer)).used_at is None

    response = await confirm(
        db_client, token, headers, text="STG_O2C_ORDERS", question_id=QUESTION_ID
    )
    assert response.status_code == 200, response.text
    [sent] = fake_service.sent("POST", f"{WI}/answers")
    assert sent.json == {
        "question_id": QUESTION_ID,
        "answer": "STG_O2C_ORDERS",
        "answered_by": "ana@aegis.test",
    }
    assert (
        code_of(await confirm(db_client, token, headers, text="again", question_id=QUESTION_ID))
        == "ACT_LINK_USED"
    )


@DB
@pytest.mark.usefixtures("service_client")
async def test_a_refused_action_gives_the_link_back(
    db_client: AsyncClient,
    session_factory: Rows,
    signer: LocalKeySigner,
    fake_service: FakeService,
) -> None:
    incident_id = await code_incident(session_factory)
    await add_work_item(
        session_factory,
        incident_id,
        status="NEEDS_INFO",
        open_question={"id": QUESTION_ID, "question": "Q?"},
    )
    fake_service.reply("POST", f"{WI}/answers", code="service_down", status=503)
    token = await link(session_factory, signer, "question.answer", incident_id, incident_id)
    headers = await auth_headers(db_client, "Operator")
    response = await confirm(db_client, token, headers, text="An answer", question_id=QUESTION_ID)
    assert response.status_code >= 400
    assert (await link_row(session_factory, token, signer)).used_at is None
    json.dumps(response.json())  # an envelope, not a stack trace
