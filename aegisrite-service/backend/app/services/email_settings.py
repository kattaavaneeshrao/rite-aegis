"""The email notification channel's settings, beside Teams (app.notifications).

An Admin sets them once for the installation in Settings, Notifications: the SMTP server, the
From address, the default recipients, which kinds of event are mailed, and whether the people
involved in an event (its approver or requester, the incident's owner) are mailed too. Where
nothing is saved, the SMTP_* values of .env apply, and where a saved value is empty the .env
value fills in. The password is sealed with the integrations key; the API only says whether one
is set and its last characters.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.integrations.addresses import host_port_origin
from app.integrations.secrets import SecretBox, hint
from app.models.email_settings import EmailSettings
from app.notifications import message as msg
from app.notifications.message import PRIORITIES, valid_recipients
from app.repositories.audit_repo import AuditRepository
from app.schemas.audit import AuditActor

SECURITIES = ("STARTTLS", "TLS", "None")
MAX_RECIPIENTS = 50
# What each kind of message is, in words an Admin recognises (the toggles in Settings).
EVENT_LABELS: dict[str, str] = {
    msg.OPENED: "Incident opened",
    msg.CLOSED: "Incident closed",
    msg.APPROVAL_REQUESTED: "Approval needed",
    msg.APPROVAL_ESCALATED: "Approval still waiting",
    msg.APPROVAL_EXPIRED: "Approval expired",
    msg.CODE_FIX_NEEDED: "Code change needed",
    msg.CODE_FIX_QUESTION: "The coding agent needs an answer",
    msg.CODE_FIX_REVIEW: "Pull request ready for review",
    msg.CODE_FIX_FAILED: "The code fix did not complete",
    msg.ENVIRONMENT_ISSUE: "Environment issue found by Pre QA",
    msg.VERIFY_FAILED: "The fix did not work",
    msg.FIX_RECORD_PENDING: "Fix record waiting for approval",
    msg.OVERSIGHT_SERIOUS: "Oversight flagged a serious problem",
    msg.WATCH_REOPENED: "The error came back during the watch",
    msg.WATCH_CLOSED: "Watch closed, the error did not come back",
}
# Everything but the good-news message, which is low priority.
DEFAULT_EVENTS: tuple[str, ...] = tuple(k for k in EVENT_LABELS if k != msg.WATCH_CLOSED)


@dataclass(frozen=True)
class EmailConfig:
    """What the email channel uses now: the saved settings, else .env's."""

    source: str  # "settings" (saved in the console) or "environment" (.env)
    enabled: bool
    host: str
    port: int
    security: str
    username: str
    password_sealed: str | None  # a saved password; else `env_password`
    password_hint: str
    env_password: str
    sender: str
    recipients: tuple[str, ...]
    events: frozenset[str]
    include_involved: bool
    min_priority: str
    updated_at: datetime | None
    updated_by: str | None

    @property
    def configured(self) -> bool:
        """A server and a From address are set: a message can be sent."""
        return bool(self.host and self.sender)

    @property
    def password_set(self) -> bool:
        return bool(self.password_sealed or self.env_password)

    def password(self, box: SecretBox) -> str:
        """The password in force (opening the saved one needs the integrations key)."""
        return box.open(self.password_sealed) if self.password_sealed else self.env_password

    def smtp_values(self, recipients: Iterable[str]) -> dict[str, object]:
        """The values `SmtpSettings.of` reads (app.notifications.senders)."""
        return {
            "host": self.host,
            "port": self.port,
            "security": self.security,
            "username": self.username,
            "sender": self.sender,
            "recipients": list(recipients),
        }


def _env_config() -> EmailConfig:
    password = settings.smtp_password
    return EmailConfig(
        source="environment",
        enabled=bool(settings.smtp_host.strip() and settings.smtp_from.strip()),
        host=settings.smtp_host.strip(),
        port=settings.smtp_port,
        security=settings.smtp_security,
        username=settings.smtp_username,
        password_sealed=None,
        password_hint=hint(password),
        env_password=password,
        sender=settings.smtp_from.strip(),
        recipients=tuple(valid_recipients(settings.smtp_recipients)),
        events=frozenset(DEFAULT_EVENTS),
        include_involved=True,
        min_priority=msg.DEFAULT_MIN_PRIORITY,
        updated_at=None,
        updated_by=None,
    )


async def load(session: AsyncSession) -> EmailConfig:
    """The settings in force now."""
    env = _env_config()
    row = await session.get(EmailSettings, 1)
    if row is None:
        return env
    sealed = row.password_sealed
    return EmailConfig(
        source="settings",
        enabled=row.enabled,
        host=row.host.strip() or env.host,
        port=row.port,
        security=row.security,
        username=row.username or env.username,
        password_sealed=sealed,
        password_hint=row.password_hint if sealed else env.password_hint,
        env_password=env.env_password,
        sender=row.sender.strip() or env.sender,
        recipients=tuple(valid_recipients(row.recipients)),
        events=frozenset(k for k in row.events if k in EVENT_LABELS),
        include_involved=row.include_involved,
        min_priority=row.min_priority,
        updated_at=row.updated_at,
        updated_by=row.updated_by,
    )


class EmailSettingsError(Exception):
    """A change that can't be made; `code` is the API's error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _audit_view(row: EmailSettings) -> dict[str, object]:
    """What is audited of the settings: everything but the password."""
    return {
        "enabled": row.enabled,
        "host": row.host,
        "port": row.port,
        "security": row.security,
        "username": row.username,
        "sender": row.sender,
        "recipients": list(row.recipients or []),
        "events": list(row.events or []),
        "include_involved": row.include_involved,
        "min_priority": row.min_priority,
    }


def _checked_recipients(recipients: list[str]) -> list[str]:
    asked = [r for r in recipients if r.strip()]
    good = valid_recipients(asked)
    if len(good) != len(asked):
        raise EmailSettingsError("EMAIL_RECIPIENT", "One of the addresses is not a valid address")
    good = list(dict.fromkeys(a.lower() for a in good))
    if len(good) > MAX_RECIPIENTS:
        raise EmailSettingsError("EMAIL_RECIPIENT", f"At most {MAX_RECIPIENTS} default addresses")
    return good


async def save(
    session: AsyncSession,
    *,
    enabled: bool,
    host: str,
    port: int,
    security: str,
    username: str,
    password: str | None,
    sender: str,
    recipients: list[str],
    events: list[str],
    include_involved: bool,
    min_priority: str,
    box: SecretBox | None,
    actor: str,
    reason: str,
    now: datetime | None = None,
) -> EmailConfig:
    """Save the settings. `password` None keeps the saved one, "" removes it, else replaces it.
    Audited (without the password); the caller commits."""
    now = now or datetime.now(UTC)
    if security not in SECURITIES:
        raise EmailSettingsError("EMAIL_SECURITY", "Security must be STARTTLS, TLS or None")
    if min_priority.upper() not in PRIORITIES:
        raise EmailSettingsError("EMAIL_PRIORITY", "Priority must be Critical, High, Medium or Low")
    unknown = [e for e in events if e not in EVENT_LABELS]
    if unknown:
        raise EmailSettingsError("EMAIL_EVENT", f"No such kind of message: {unknown[0]}")
    good = _checked_recipients(recipients)
    if sender.strip() and not msg.ADDRESS.fullmatch(sender.strip()):
        raise EmailSettingsError("EMAIL_SENDER", "The From address must be one valid address")
    have_host = bool(host.strip() or settings.smtp_host.strip())
    have_sender = bool(sender.strip() or settings.smtp_from.strip())
    if enabled and not (have_host and have_sender):
        raise EmailSettingsError("EMAIL_INCOMPLETE", "Email needs an SMTP host and a From address")
    if password is None:
        # Keeping the saved (or .env) password: it is only for the server it was given for.
        current = await load(session)
        if current.password_set and host_port_origin(current.host) != host_port_origin(
            host.strip() or current.host
        ):
            raise EmailSettingsError(
                "EMAIL_PASSWORD_NEEDS_REENTRY",
                "The SMTP server changed, so the saved password is not sent to it: enter the "
                "password again for the new server (or remove it)",
            )
    row = await session.get(EmailSettings, 1)
    before = None if row is None else _audit_view(row)
    if row is None:
        row = EmailSettings(id=1, password_sealed=None, password_hint="")
        session.add(row)
    if password is not None:
        if password == "":
            row.password_sealed, row.password_hint = None, ""
        else:
            if box is None:
                raise EmailSettingsError("SECRETS_UNAVAILABLE", "Secrets can't be stored")
            row.password_sealed, row.password_hint = box.seal(password), hint(password)
    row.enabled, row.host, row.port, row.security = enabled, host.strip(), port, security
    row.username, row.sender = username.strip(), sender.strip()
    row.recipients, row.events = good, list(dict.fromkeys(events))
    row.include_involved, row.min_priority = include_involved, min_priority.upper()
    row.updated_by, row.updated_at = actor, now
    after = _audit_view(row)
    if password is not None:
        after["password"] = "removed" if password == "" else "changed"
    await AuditRepository(session).append_block(
        "EMAIL_SETTINGS_CHANGED",
        {"from": before, "to": after},
        actor=AuditActor.user(actor),
        target_type="notification_email_settings",
        target_id="email",
        reason=reason,
    )
    await session.flush()
    return await load(session)
