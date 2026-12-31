"""The notifications outbox poller.

One pass (Celery beat starts one every 15 seconds, app.tasks.notifications):

1. Reads each environment's saved System Map and lists its Teams and Email boxes.
2. For each box, finds the timeline events of the environment's incidents it hasn't been told
   about yet and tells it: incident opened, approval needed, approval escalated, approval
   expired, and incident closed (only where the "opened" message was sent to that same box).
   Also, from Aegis v2 B7, the serious reviews Oversight made of decisions (`oversight_serious`,
   read from `oversight_reviews`, not held back by the box's priority: people are asked to look).
3. Retries the messages that failed, 1, 2, 4 and 8 minutes after each failure, then gives up.

Nothing in the workflows changes: the poller only reads the timeline (incident_events).

A message is recorded in `notification_deliveries` *before* it is sent. The table's unique key
(event, channel, box) makes the insert the claim: of two passes that overlap, one inserts and
sends, the other finds the row and moves on. `next_attempt_at` leases the row while it is sent.
A box that fails never stops another box or another event, and an error is logged and counted,
never raised. What is stored and logged holds no secret and no webhook address.
"""

import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import String, and_, cast, exists, false, or_, select, true, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.executor.signing import Signer, SigningUnavailableError, load_signer
from app.integrations import maps
from app.integrations.secrets import SecretBox, SecretsUnavailableError, secret_box
from app.models.approval import Approval
from app.models.incident import Incident
from app.models.incident_event import IncidentEvent
from app.models.notification import NotificationDelivery as Delivery
from app.models.oversight import OversightReview
from app.models.product import Environment, Product
from app.notifications import actlinks, recipients
from app.notifications.message import (
    APPROVAL_ESCALATED,
    APPROVAL_EXPIRED,
    APPROVAL_REQUESTED,
    CLOSED,
    CODE_FIX_FAILED,
    CODE_FIX_NEEDED,
    CODE_FIX_QUESTION,
    CODE_FIX_REVIEW,
    ENVIRONMENT_ISSUE,
    FIX_RECORD_PENDING,
    KINDS,
    OPENED,
    OVERSIGHT_SERIOUS,
    VERIFY_FAILED,
    WATCH_CLOSED,
    WATCH_REOPENED,
    NoticeEvent,
    allowed_priorities,
    build_email,
    link_for,
    since_text,
    teams_payload,
)
from app.notifications.senders import (
    DeliveryError,
    EmailSender,
    SmtpSettings,
    TeamsSender,
    safe_text,
)
from app.oversight.types import DECISION_OWNER
from app.services import email_settings, http_hosts
from app.services.email_settings import EmailConfig
from app.services.people_names import scrub
from app.workflows import lifecycle

logger = logging.getLogger(__name__)

# A failed send is tried again after each of these, then marked gave_up: 5 attempts in all.
RETRY_MINUTES = (1, 2, 4, 8)
# How long a send in progress holds its row; longer than any send takes (Teams 10 s, SMTP 15 s).
LEASE = timedelta(minutes=2)
# A box is never told about an event older than this, nor older than its map version.
FRESH = timedelta(minutes=15)
# Events looked at per box and pass; a busy minute is finished by the next passes.
BATCH = 100

CHANNELS = {"teams": "teams", "email": "email"}  # component type -> channel
# The Email channel an Admin sets up once in Settings (app.services.email_settings) is one more
# box on every environment, with this id; its deliveries are recorded and retried like a map box's.
SETTINGS_EMAIL_BOX = "settings-email"
_NEVER = datetime(1970, 1, 1, tzinfo=UTC)
APPROVAL_EVENTS = {
    "APPROVAL_REQUESTED": APPROVAL_REQUESTED,
    "APPROVAL_ESCALATED": APPROVAL_ESCALATED,
    "APPROVAL_EXPIRED": APPROVAL_EXPIRED,
}
CLOSING_EVENTS = ("CLOSED", "RESOLVED")
# People are asked to act, so like approvals these are not held back by the box's priority.
CODE_FIX_EVENT = "CODE_CHANGE_NEEDED"
# Aegis v2 Phase 6: the code fix's own events (app.sdlc), asking people to act or telling them it
# did not work out; also not held back by the box's priority.
SDLC_EVENTS = {
    "CODE_FIX_QUESTION": CODE_FIX_QUESTION,
    "CODE_FIX_READY": CODE_FIX_REVIEW,
    "CODE_FIX_FAILED": CODE_FIX_FAILED,
    "CODE_FIX_CLOSED": CODE_FIX_FAILED,
    "CODE_FIX_REFUSED": CODE_FIX_FAILED,
    "CODE_FIX_SUBMIT_FAILED": CODE_FIX_FAILED,
    # Planning (or the coding agent) has used all its rounds: people decide what next.
    "PLANNING_ROUNDS_EXHAUSTED": CODE_FIX_FAILED,
    # Pre QA found the environment at fault: a person fixes it and confirms in Aegis.
    "CODE_FIX_ENVIRONMENT_ISSUE": ENVIRONMENT_ISSUE,
    # The error came back during Oversight's watch (reopened, or flagged after one reopen).
    "OVERSIGHT_WATCH_REOPENED": WATCH_REOPENED,
    "OVERSIGHT_WATCH_FLAGGED": WATCH_REOPENED,
}
# The watch closing with no recurrence is good news: low priority, so only a box that asked to be
# told about LOW priority gets it.
WATCH_CLOSED_EVENT = "OVERSIGHT_WATCH_CLOSED"
WATCH_CLOSED_PRIORITY = "LOW"
WATCH_REOPENED_PRIORITY = "HIGH"
# The settings that switch a kind of code-fix message off (config.py), by timeline event type.
_SWITCH_OF_EVENT = {
    "CODE_FIX_READY": "notify_code_fix_pr_ready",
    "CODE_FIX_ENVIRONMENT_ISSUE": "notify_code_fix_environment_issue",
    "CODE_FIX_QUESTION": "notify_code_fix_question",
    "CODE_FIX_FAILED": "notify_code_fix_failed",
    "CODE_FIX_CLOSED": "notify_code_fix_failed",
    "CODE_FIX_REFUSED": "notify_code_fix_failed",
    "CODE_FIX_SUBMIT_FAILED": "notify_code_fix_failed",
    "PLANNING_ROUNDS_EXHAUSTED": "notify_code_fix_failed",
    "OVERSIGHT_WATCH_CLOSED": "notify_watch_closed",
    "OVERSIGHT_WATCH_REOPENED": "notify_watch_reopened",
    "OVERSIGHT_WATCH_FLAGGED": "notify_watch_reopened",
}


def event_types_of(kinds: set[str]) -> list[str]:
    """The timeline event types whose messages are of these kinds."""
    types = [
        t for t, k in {**APPROVAL_EVENTS, **SDLC_EVENTS, **VERIFY_EVENTS}.items() if k in kinds
    ]
    for kind, own in (
        (CODE_FIX_NEEDED, [CODE_FIX_EVENT]),
        (WATCH_CLOSED, [WATCH_CLOSED_EVENT]),
        (FIX_RECORD_PENDING, [FIX_RECORD_EVENT]),
        (OPENED, ["DETECTED", "CONFIRMED"]),
        (CLOSED, list(CLOSING_EVENTS)),
    ):
        if kind in kinds:
            types += own
    return types


def switched_off() -> list[str]:
    """The timeline event types whose messages an operator has turned off in the settings."""
    return [t for t, name in _SWITCH_OF_EVENT.items() if not getattr(settings, name)]


# Aegis v2 B6. Unlike the two above these follow the box's minimum priority, like "opened" does:
# VERIFY_RETRY and VERIFY_GAVE_UP say the fix did not work; FIX_RECORD_DRAFTED says a fix record
# waits for a person.
VERIFY_EVENTS = {"VERIFY_RETRY": VERIFY_FAILED, "VERIFY_GAVE_UP": VERIFY_FAILED}
FIX_RECORD_EVENT = "FIX_RECORD_DRAFTED"
# A serious review of a decision with no incident has no priority of its own.
DEFAULT_REVIEW_PRIORITY = "HIGH"
_UNIQUE = "uq_notification_deliveries_event_channel_box"
_MAX_ASKED_STEPS = 5


@dataclass(frozen=True)
class Box:
    """A Teams or Email box on an environment's saved map."""

    product: str
    environment: str
    environment_id: uuid.UUID
    component_id: str
    channel: str
    values: dict[str, Any]
    saved_at: datetime
    # The Email channel of Settings rather than a box of the map.
    from_settings: bool = False

    @property
    def key(self) -> tuple[str, str, str, str]:
        return (self.product, self.environment, self.component_id, self.channel)


@dataclass
class PassResult:
    sent: int = 0
    failed: int = 0
    gave_up: int = 0

    def count(self, status: str) -> None:
        if status == "sent":
            self.sent += 1
        elif status == "gave_up":
            self.gave_up += 1
        else:
            self.failed += 1

    def as_dict(self) -> dict[str, int]:
        return {"sent": self.sent, "failed": self.failed, "gave_up": self.gave_up}


def _kind_of(event: IncidentEvent) -> str:
    if event.type in APPROVAL_EVENTS:
        return APPROVAL_EVENTS[event.type]
    if event.type == CODE_FIX_EVENT:
        return CODE_FIX_NEEDED
    if event.type in SDLC_EVENTS:
        return SDLC_EVENTS[event.type]
    if event.type == WATCH_CLOSED_EVENT:
        return WATCH_CLOSED
    if event.type in VERIFY_EVENTS:
        return VERIFY_EVENTS[event.type]
    if event.type == FIX_RECORD_EVENT:
        return FIX_RECORD_PENDING
    return CLOSED if event.type in CLOSING_EVENTS else OPENED


def _step_lines(plan: Any) -> tuple[str, ...]:
    lines: list[str] = []
    if isinstance(plan, list):
        for step in plan[:_MAX_ASKED_STEPS]:
            if isinstance(step, dict):
                text = " ".join(str(step.get("preview") or step.get("name") or "").split())
                code = str(step.get("code") or "").strip()
                if text or code:
                    lines.append((f"{code}: {text}" if code and text else code or text)[:300])
    return tuple(lines)


def _verify_failure(event_type: str, data: dict[str, Any]) -> str:
    """What failed, in a sentence or two: the failed checks, then what happens next."""
    failed = [
        str(c.get("detail", ""))
        for c in data.get("checks") or []
        if isinstance(c, dict) and c.get("status") == "failed"
    ]
    what = "; ".join(f for f in failed if f) or "the checks did not pass"
    after = (
        "Aegis has sent it back to Diagnose to look again."
        if event_type == "VERIFY_RETRY"
        else "A second attempt failed, so it needs people."
    )
    return f"{after} Failed: {what}."


def _short(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _code_fix_text(event_type: str, data: dict[str, Any]) -> str:
    """What a code fix message says, from its timeline entry (Aegis v2 Phase 6)."""
    who = str(data.get("approver") or "the approver")
    if event_type == "CODE_FIX_QUESTION":
        return f"Asking {who}: {data.get('question') or ''}"
    if event_type == "CODE_FIX_READY":
        return (
            f"CI is green on the pull request {data.get('pr_url') or ''}. {who}: review it in "
            "Aegis, and merge it on GitHub or ask for changes."
        )
    if event_type == "PLANNING_ROUNDS_EXHAUSTED":
        return (
            f"{data.get('reason') or 'Planning used all its rounds'}. Nothing was merged; "
            "open the incident to decide what next."
        )
    if event_type == "CODE_FIX_ENVIRONMENT_ISSUE":
        found = _short(data.get("summary") or "Pre QA found a problem with the environment", 140)
        fix = _short(data.get("suggested_fix"), 140)
        return (
            f"Pre QA found: {found}."
            + (f" Suggested fix: {fix}." if fix else "")
            + " Once it is fixed, confirm it in Aegis so the code fix carries on."
        )
    if event_type == "OVERSIGHT_WATCH_CLOSED":
        return (
            "Oversight watched the deployed fix for the whole watch and the error did not "
            f"come back ({data.get('checks') or 0} checks). The incident needs nothing more."
        )
    if event_type in ("OVERSIGHT_WATCH_REOPENED", "OVERSIGHT_WATCH_FLAGGED"):
        return (
            "The error came back during Oversight's watch of the deployed fix: "
            f"{_short(data.get('summary'), 140) or 'seen again'}. "
            f"{_short(data.get('next_step'), 140)}."
        )
    if event_type == "CODE_FIX_CLOSED":
        return (
            f"The pull request {data.get('pr_url') or ''} was closed without merging. "
            "Planning is asked again."
        )
    if event_type == "CODE_FIX_REFUSED":
        return f"The SDLC Service refused it ({data.get('reason')}): {data.get('detail') or ''}"
    if event_type == "CODE_FIX_SUBMIT_FAILED":
        return (
            f"It could not be sent to the SDLC Service after {data.get('attempts')} tries: "
            f"{data.get('error') or ''}"
        )
    if data.get("reason") == "cancelled":
        return f"The code fix was cancelled. {data.get('detail') or ''}".strip()
    return f"Ended: {data.get('reason')}. {data.get('detail') or ''} Planning is asked again."


async def in_names(session: AsyncSession, notice: NoticeEvent) -> NoticeEvent:
    """The message with every person named by their name in the people table (else their role,
    else "a person"): an email address becomes that, and the redaction token a model or a policy
    left where an address was becomes plain words. Applies to every kind of message, since any
    of them can quote a person's words (a close's note, a review's reason)."""
    texts = [notice.title, notice.summary, notice.reason or "", notice.entity, *notice.asked]
    title, summary, reason, entity, *asked = await scrub(session, *texts)
    return replace(
        notice,
        title=title,
        summary=summary,
        reason=reason if notice.reason is not None else None,
        entity=entity,
        asked=tuple(asked),
    )


class Notifier:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        secrets: Callable[[], SecretBox] = secret_box,
        teams: TeamsSender | None = None,
        email: EmailSender | None = None,
        console_base_url: str | None = None,
        signer: Callable[[], Signer] = load_signer,
    ) -> None:
        self._factory = session_factory
        self._secrets = secrets
        self._teams = teams or TeamsSender()
        self._email = email or EmailSender()
        self._console_base_url = console_base_url
        self._signer = signer
        self._mail_config: EmailConfig | None = None

    # --- one pass ---

    async def run_pass(self, now: datetime | None = None) -> PassResult:
        now = now or datetime.now(UTC)
        result = PassResult()
        # The addresses Admins allow over plain http, which the sender's checks read.
        async with self._factory() as session:
            await http_hosts.refresh(session)
            self._mail_config = await email_settings.load(session)
            boxes = await self._boxes(session)
        cache: dict[tuple[uuid.UUID, str], dict[str, str]] = {}
        await self._retries({b.key: b for b in boxes}, now, result, cache)
        for box in boxes:
            try:
                await self._news(box, now, result, cache)
            except Exception:  # one box's trouble (a database error) doesn't stop the others
                logger.exception(
                    "Notifications: couldn't look for new events for %s box %s of %s/%s",
                    box.channel,
                    box.component_id,
                    box.product,
                    box.environment,
                )
        return result

    async def _boxes(self, session: AsyncSession) -> list[Box]:
        found: list[Box] = []
        rows = await session.execute(
            select(Environment, Product.key).join(Product, Product.id == Environment.product_id)
        )
        mail = self._mail_config
        for environment, product_key in rows.all():
            if mail is not None and mail.enabled and mail.configured:
                found.append(
                    Box(
                        product=product_key,
                        environment=environment.key,
                        environment_id=environment.id,
                        component_id=SETTINGS_EMAIL_BOX,
                        channel="email",
                        values={"min_priority": mail.min_priority},
                        saved_at=mail.updated_at or _NEVER,
                        from_settings=True,
                    )
                )
            version = await maps.latest(session, environment.id)
            if version is None:
                continue
            for component in version.body.get("components", []):
                channel = CHANNELS.get(component.get("type", ""))
                if channel:
                    found.append(
                        Box(
                            product=product_key,
                            environment=environment.key,
                            environment_id=environment.id,
                            component_id=component["id"],
                            channel=channel,
                            values=component.get("values") or {},
                            saved_at=version.saved_at,
                        )
                    )
        return found

    # --- new events ---

    async def _news(
        self,
        box: Box,
        now: datetime,
        result: PassResult,
        cache: dict[tuple[uuid.UUID, str], dict[str, str]],
    ) -> None:
        notices = await self._unsent(box, now)
        for notice in notices:
            delivery_id = await self._claim(box, notice, now)
            if delivery_id is None:
                continue  # another pass has it
            await self._deliver(delivery_id, box, notice, now, result, cache)

    async def _unsent(self, box: Box, now: datetime) -> list[NoticeEvent]:
        """The events this box hasn't been told about, that it should be, oldest first."""
        since = max(now - FRESH, box.saved_at)
        allowed = allowed_priorities(box.values.get("min_priority"))
        about_it = and_(
            Delivery.box_id == box.component_id,
            Delivery.channel == box.channel,
        )
        already = exists().where(about_it, Delivery.event_id == cast(IncidentEvent.id, String))
        opened_sent = exists().where(
            about_it,
            Delivery.incident_id == IncidentEvent.incident_id,
            Delivery.kind == OPENED,
            Delivery.status == "sent",
        )
        opens = and_(
            or_(
                and_(
                    IncidentEvent.type == "DETECTED",
                    IncidentEvent.seq == 1,
                    ~IncidentEvent.data.op("?")("suspected"),
                    # Raised during a storm: the U02 summary's "opened" stands for it.
                    ~IncidentEvent.data.op("?")("storm"),
                ),
                IncidentEvent.type == "CONFIRMED",
            ),
            Incident.priority.in_(allowed),
        )
        closes = and_(
            IncidentEvent.type.in_(CLOSING_EVENTS), Incident.priority.in_(allowed), opened_sent
        )
        approvals = IncidentEvent.type.in_((*APPROVAL_EVENTS, CODE_FIX_EVENT, *SDLC_EVENTS))
        watch_closed = and_(
            IncidentEvent.type == WATCH_CLOSED_EVENT,
            Incident.priority.in_(allowed) if WATCH_CLOSED_PRIORITY in allowed else false(),
        )
        off = switched_off()
        mail = self._mail_config if box.from_settings else None
        if mail is not None:
            # Only the kinds of message the Email settings send.
            off += event_types_of(set(KINDS) - mail.events)
        verifying = and_(
            IncidentEvent.type.in_((*VERIFY_EVENTS, FIX_RECORD_EVENT)),
            Incident.priority.in_(allowed),
        )
        async with self._factory() as session:
            rows = (
                await session.execute(
                    select(IncidentEvent, Incident)
                    .join(Incident, Incident.id == IncidentEvent.incident_id)
                    .where(
                        Incident.environment_id == box.environment_id,
                        IncidentEvent.occurred_at >= since,
                        or_(opens, closes, approvals, verifying, watch_closed),
                        IncidentEvent.type.notin_(off),
                        ~already,
                    )
                    .order_by(IncidentEvent.occurred_at, IncidentEvent.seq)
                    .limit(BATCH)
                )
            ).all()
            notices = [
                await in_names(session, await self._notice(session, event, incident))
                for event, incident in rows
            ]
            seen = exists().where(about_it, Delivery.event_id == cast(OversightReview.id, String))
            no_reviews = mail is not None and OVERSIGHT_SERIOUS not in mail.events
            serious = await session.scalars(
                select(OversightReview)
                .where(
                    OversightReview.product == box.product,
                    OversightReview.environment == box.environment,
                    OversightReview.verdict == "serious",
                    OversightReview.reviewed_at >= since,
                    ~seen,
                    false() if no_reviews else true(),
                )
                .order_by(OversightReview.reviewed_at)
                .limit(BATCH)
            )
            notices += [
                await in_names(session, await self._review_notice(session, review))
                for review in serious
            ]
            if mail is not None:
                notices = [n for n in notices if n.kind in mail.events]
            return notices

    @staticmethod
    async def _review_notice(session: AsyncSession, review: OversightReview) -> NoticeEvent:
        """The message about a serious Oversight review: the decision, and why it is serious."""
        incident = await session.get(Incident, review.incident_id) if review.incident_id else None
        return NoticeEvent(
            event_id=str(review.id),
            incident_id=str(review.incident_id) if review.incident_id else None,
            kind=OVERSIGHT_SERIOUS,
            product=review.product,
            environment=review.environment,
            priority=incident.priority if incident else DEFAULT_REVIEW_PRIORITY,
            title=review.decision_summary,
            entity=incident.entity if incident else "-",
            rule_id=incident.rule_id if incident else "-",
            summary=f"Oversight's review of {DECISION_OWNER.get(review.agent, 'a decision')}: "
            f"{review.verdict}",
            occurred_at=review.reviewed_at,
            reason=review.reason[:300],
        )

    @staticmethod
    async def _notice(
        session: AsyncSession,
        event: IncidentEvent,
        incident: Incident,
        kind: str | None = None,
    ) -> NoticeEvent:
        kind = kind or _kind_of(event)
        data = event.data or {}
        asked: tuple[str, ...] = ()
        reason: str | None = None
        expires_at: str | None = None
        approval_id: str | None = None
        if kind in APPROVAL_EVENTS.values():
            approval = None
            if data.get("approval_id"):
                approval_id = str(data["approval_id"])
                approval = await session.get(Approval, uuid.UUID(approval_id))
            plan = (approval.plan if approval else None) or data.get("plan")
            asked = _step_lines(plan) or _step_lines([approval.preview] if approval else None)
            if approval is not None and kind == APPROVAL_REQUESTED:
                expires_at = since_text(approval.expires_at)
            if kind == APPROVAL_ESCALATED:
                reason = "Nobody has decided yet; it needs attention."
            elif kind == APPROVAL_EXPIRED:
                reason = str(data.get("reason") or "Nobody decided before it expired.")
        elif kind == CODE_FIX_NEEDED:
            reason = str(data.get("code_change") or data.get("reason") or "")
        elif kind in (
            CODE_FIX_QUESTION,
            CODE_FIX_REVIEW,
            CODE_FIX_FAILED,
            ENVIRONMENT_ISSUE,
            WATCH_CLOSED,
            WATCH_REOPENED,
        ):
            reason = _code_fix_text(event.type, data)
        elif kind == VERIFY_FAILED:
            reason = _verify_failure(event.type, data)
        elif kind == FIX_RECORD_PENDING:
            reason = (
                f"Verify drafted a fix record: {data.get('title') or incident.title}. "
                "Approve it to add it to the knowledge base, or reject it."
            )
        elif kind == CLOSED:
            if event.type == "RESOLVED":
                reason = "Resolved: the action ran and was verified."
            else:
                reason = str(data.get("reason") or data.get("close_reason") or "")
        probe_name = (
            str((incident.diagnostic_pack["probe"] or {}).get("name") or "") or None
            if lifecycle.is_component_down(incident.diagnostic_pack)
            else None
        )
        return NoticeEvent(
            event_id=str(event.id),
            incident_id=str(incident.id),
            kind=kind,
            product=incident.product,
            environment=incident.environment,
            priority={
                WATCH_CLOSED: WATCH_CLOSED_PRIORITY,
                WATCH_REOPENED: WATCH_REOPENED_PRIORITY,
            }.get(kind, incident.priority),
            # The diagnosis's title once there is one (an unknown fault's cause), as on screen.
            title=incident.display_title or incident.title,
            entity=probe_name or incident.entity,
            component_down=probe_name is not None,
            rule_id=incident.rule_id,
            summary=incident.summary,
            occurred_at=event.occurred_at,
            asked=asked,
            reason=reason[:300] if reason else None,
            expires_at=expires_at,
            approval_id=approval_id,
        )

    async def _claim(self, box: Box, notice: NoticeEvent, now: datetime) -> uuid.UUID | None:
        """Record the message before sending it. None when the box already has a row for it."""
        statement = (
            pg_insert(Delivery)
            .values(
                id=uuid.uuid4(),
                event_id=notice.event_id,
                incident_id=uuid.UUID(notice.incident_id) if notice.incident_id else None,
                product=notice.product,
                environment=notice.environment,
                kind=notice.kind,
                channel=box.channel,
                box_id=box.component_id,
                status="failed",
                attempts=0,
                created_at=now,
                next_attempt_at=now + LEASE,
            )
            .on_conflict_do_nothing(constraint=_UNIQUE)
            .returning(Delivery.id)
        )
        async with self._factory() as session:
            claimed: uuid.UUID | None = await session.scalar(statement)
            await session.commit()
        return claimed

    # --- sending, and what follows ---

    async def _deliver(
        self,
        delivery_id: uuid.UUID,
        box: Box,
        notice: NoticeEvent,
        now: datetime,
        result: PassResult,
        cache: dict[tuple[uuid.UUID, str], dict[str, str]],
    ) -> None:
        error = await self._attempt(box, notice, cache)
        status, attempts = await self._finish(delivery_id, error, now)
        result.count(status)
        where = (box.channel, box.component_id, box.product, box.environment, notice.kind)
        if error is None:
            logger.info("Notification sent: %s box %s of %s/%s (%s)", *where)
        else:
            logger.warning(
                "Notification %s: %s box %s of %s/%s (%s), attempt %d: %s",
                status,
                *where,
                attempts,
                error,
            )

    async def _attempt(
        self,
        box: Box,
        notice: NoticeEvent,
        cache: dict[tuple[uuid.UUID, str], dict[str, str]],
    ) -> str | None:
        """Send one message. None when sent, else a safe sentence on why not; never raises."""
        secrets: dict[str, str] = {}
        try:
            if box.from_settings:
                return await self._attempt_settings_email(notice)
            secrets = await self._opened(box, cache)
            base = (
                settings.console_base_url
                if self._console_base_url is None
                else self._console_base_url
            )
            link = link_for(base, notice.incident_id, notice.kind)
            buttons = await self._buttons(base, box, notice)
            if box.channel == "teams":
                await self._teams.post(
                    secrets.get("webhook", ""), teams_payload(notice, link, buttons)
                )
            else:
                smtp = SmtpSettings.of(box.values, secrets)
                message = build_email(
                    notice, link, sender=smtp.sender, recipients=smtp.recipients, actions=buttons
                )
                await self._email.send(smtp, message)
            return None
        except DeliveryError as exc:
            return safe_text(str(exc), secrets.values())
        except SecretsUnavailableError:
            return "The integrations key can't open this box's secrets"
        except Exception as exc:  # only its type: what it says might hold an address
            return f"Unexpected error ({type(exc).__name__})"

    async def _attempt_settings_email(self, notice: NoticeEvent) -> str | None:
        """The Email channel of Settings: to the default list and the people involved, with the
        link to the incident (no action buttons)."""
        config = self._mail_config
        if config is None or not config.enabled or not config.configured:
            return "Email is switched off in Settings"
        password = ""
        try:
            password = config.password(self._secrets())
            async with self._factory() as session:
                people = (
                    await recipients.involved(session, notice) if config.include_involved else []
                )
            to = recipients.merge(config.recipients, people)
            if not to:
                return "Email has no recipients: add a default address in Settings"
            smtp = SmtpSettings.of(config.smtp_values(to), {"password": password})
            base = (
                settings.console_base_url
                if self._console_base_url is None
                else self._console_base_url
            )
            link = link_for(base, notice.incident_id, notice.kind)
            message = build_email(notice, link, sender=smtp.sender, recipients=smtp.recipients)
            await self._email.send(smtp, message)
            return None
        except DeliveryError as exc:
            return safe_text(str(exc), [password])
        except SecretsUnavailableError:
            return "The integrations key can't open the saved email password"

    async def _buttons(self, base: str, box: Box, notice: NoticeEvent) -> list[tuple[str, str]]:
        """The message's Approve, Reject, Confirm resolved or Answer buttons: each a fresh signed,
        single-use link to the console's confirmation page. A message that has none, or can't be
        given them (no console address, no signing key), goes out with just "Open in Aegis"."""
        wanted = actlinks.BUTTONS.get(notice.kind, ())
        if not wanted or not base.strip() or not notice.incident_id:
            return []
        try:
            signer = self._signer()
            made: list[tuple[str, str]] = []
            async with self._factory() as session:
                for action, title in wanted:
                    subject = actlinks.subject_of(action, notice)
                    if subject is None:
                        continue
                    token = await actlinks.mint(
                        session,
                        signer,
                        action=action,
                        subject=subject,
                        incident_id=notice.incident_id,
                        channel=box.channel,
                    )
                    url = actlinks.act_url(base, token)
                    if url:
                        made.append((title, url))
                await session.commit()
            return made
        except SigningUnavailableError:
            logger.warning("Notifications: no signing key, so no action buttons on %s", notice.kind)
        except Exception:
            logger.exception("Notifications: couldn't make action buttons for %s", notice.kind)
        return []

    async def _opened(
        self, box: Box, cache: dict[tuple[uuid.UUID, str], dict[str, str]]
    ) -> dict[str, str]:
        key = (box.environment_id, box.component_id)
        if key not in cache:
            async with self._factory() as session:
                cache[key] = await maps.opened_secrets(
                    session, box.environment_id, box.component_id, self._secrets(), draft=False
                )
        return cache[key]

    async def _finish(
        self, delivery_id: uuid.UUID, error: str | None, now: datetime
    ) -> tuple[str, int]:
        """Record how an attempt went: sent, or failed with the next try, or gave_up."""
        async with self._factory() as session:
            row = await session.get(Delivery, delivery_id, with_for_update=True)
            if row is None:
                raise RuntimeError("the notification delivery no longer exists")
            row.attempts += 1
            if error is None:
                row.status, row.sent_at = "sent", now
                row.last_error, row.next_attempt_at = None, None
            else:
                row.last_error = error
                if row.attempts > len(RETRY_MINUTES):
                    row.status, row.next_attempt_at = "gave_up", None
                else:
                    wait = timedelta(minutes=RETRY_MINUTES[row.attempts - 1])
                    row.status, row.next_attempt_at = "failed", now + wait
            await session.commit()
            return row.status, row.attempts

    # --- retries ---

    async def _retries(
        self,
        live: dict[tuple[str, str, str, str], Box],
        now: datetime,
        result: PassResult,
        cache: dict[tuple[uuid.UUID, str], dict[str, str]],
    ) -> None:
        async with self._factory() as session:
            due = list(
                await session.scalars(
                    select(Delivery.id)
                    .where(Delivery.status == "failed", Delivery.next_attempt_at <= now)
                    .order_by(Delivery.next_attempt_at)
                    .limit(BATCH)
                )
            )
        for delivery_id in due:
            try:
                await self._retry(delivery_id, live, now, result, cache)
            except Exception:
                logger.exception("Notifications: couldn't retry delivery %s", delivery_id)

    async def _retry(
        self,
        delivery_id: uuid.UUID,
        live: dict[tuple[str, str, str, str], Box],
        now: datetime,
        result: PassResult,
        cache: dict[tuple[uuid.UUID, str], dict[str, str]],
    ) -> None:
        async with self._factory() as session:
            # Take the lease: only one pass retries a row at a time.
            taken = await session.scalar(
                update(Delivery)
                .where(
                    Delivery.id == delivery_id,
                    Delivery.status == "failed",
                    Delivery.next_attempt_at <= now,
                )
                .values(next_attempt_at=now + LEASE)
                .returning(Delivery.id)
            )
            await session.commit()
            if taken is None:
                return
            row = await session.get(Delivery, delivery_id)
            if row is None:
                raise RuntimeError("the notification delivery no longer exists")
            box = live.get((row.product, row.environment, row.box_id, row.channel))
            notice: NoticeEvent | None = None
            if row.kind == OVERSIGHT_SERIOUS:
                review = await session.get(OversightReview, uuid.UUID(row.event_id))
                notice = await self._review_notice(session, review) if review else None
            else:
                event = await session.get(IncidentEvent, uuid.UUID(row.event_id))
                incident = await session.get(Incident, event.incident_id) if event else None
                if event is not None and incident is not None:
                    notice = await self._notice(session, event, incident, row.kind)
        if box is None or notice is None:
            await self._give_up(delivery_id, "The box is no longer on the saved map")
            result.count("gave_up")
            return
        await self._deliver(delivery_id, box, notice, now, result, cache)

    async def _give_up(self, delivery_id: uuid.UUID, why: str) -> None:
        async with self._factory() as session:
            await session.execute(
                update(Delivery)
                .where(Delivery.id == delivery_id)
                .values(status="gave_up", last_error=why, next_attempt_at=None)
            )
            await session.commit()
