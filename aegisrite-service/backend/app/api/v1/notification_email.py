"""The email notification channel's settings and Send test email, for an Admin (Settings,
Notifications). The password is never returned: only whether one is set and its last characters."""

import time
from collections import deque
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_db, require_any_role
from app.api.v1.maps import Box
from app.core.errors import HTTP_422, AppError
from app.integrations.secrets import SecretsUnavailableError
from app.notifications.message import build_test_email, valid_recipients
from app.notifications.senders import DeliveryError, EmailSender, SmtpSettings, safe_text
from app.schemas.auth import CurrentUser
from app.schemas.common import APIResponse, Reason
from app.services import email_settings
from app.services.email_settings import EmailConfig

router = APIRouter(
    prefix="/settings/notifications/email",
    tags=["notification email"],
    dependencies=[Depends(get_current_user)],
)

Session = Annotated[AsyncSession, Depends(get_db)]
Admin = Annotated[CurrentUser, Depends(require_any_role("Admin"))]
FreshAdmin = Annotated[CurrentUser, Depends(require_any_role("Admin", fresh=True))]

# Send test email: at most this many in a minute, so the button cannot be used to flood an inbox.
TEST_PER_MINUTE = 5
_recent_tests: deque[float] = deque()


def get_email_sender() -> EmailSender:
    """Sends the test email; tests replace it."""
    return EmailSender()


Sender = Annotated[EmailSender, Depends(get_email_sender)]


class EventRead(BaseModel):
    kind: str
    label: str
    enabled: bool


class EmailSettingsRead(BaseModel):
    # "settings" (saved here) or "environment" (the SMTP_* values of the server's .env).
    source: str
    enabled: bool
    configured: bool
    host: str
    port: int
    security: str
    username: str
    sender: str
    password_set: bool
    password_hint: str
    recipients: list[str]
    include_involved: bool
    min_priority: str
    events: list[EventRead]
    updated_by: str | None
    updated_at: datetime | None


class EmailSettingsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool
    host: str = Field(max_length=255)
    port: int = Field(ge=1, le=65535)
    security: Literal["STARTTLS", "TLS", "None"]
    username: str = Field(default="", max_length=254)
    # Omitted or null: keep the saved password. An empty string removes it.
    password: str | None = Field(default=None, max_length=512, repr=False)
    sender: str = Field(max_length=254)
    recipients: list[str] = Field(max_length=200)
    include_involved: bool = True
    min_priority: str = Field(default="High", max_length=8)
    events: list[str]
    reason: Reason


class TestIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Where to send it; omitted: the default recipients.
    to: list[str] | None = None


class TestRead(BaseModel):
    ok: bool
    detail: str
    latency_ms: int


def _view(config: EmailConfig) -> EmailSettingsRead:
    return EmailSettingsRead(
        source=config.source,
        enabled=config.enabled,
        configured=config.configured,
        host=config.host,
        port=config.port,
        security=config.security,
        username=config.username,
        sender=config.sender,
        password_set=config.password_set,
        password_hint=config.password_hint,
        recipients=list(config.recipients),
        include_involved=config.include_involved,
        min_priority=config.min_priority.title(),
        events=[
            EventRead(kind=kind, label=label, enabled=kind in config.events)
            for kind, label in email_settings.EVENT_LABELS.items()
        ],
        updated_by=config.updated_by,
        updated_at=config.updated_at,
    )


@router.get("", response_model=APIResponse[EmailSettingsRead])
async def read_email_settings(session: Session, _admin: Admin) -> APIResponse[EmailSettingsRead]:
    """The email channel as it is now: the saved settings, else the server's SMTP_* values."""
    return APIResponse(success=True, data=_view(await email_settings.load(session)))


@router.put("", response_model=APIResponse[EmailSettingsRead])
async def save_email_settings(
    body: EmailSettingsIn, session: Session, user: FreshAdmin, box: Box
) -> APIResponse[EmailSettingsRead]:
    """Save the email channel's settings (audited, without the password)."""
    try:
        config = await email_settings.save(
            session,
            enabled=body.enabled,
            host=body.host,
            port=body.port,
            security=body.security,
            username=body.username,
            password=body.password,
            sender=body.sender,
            recipients=body.recipients,
            events=body.events,
            include_involved=body.include_involved,
            min_priority=body.min_priority,
            box=box,
            actor=user.email,
            reason=body.reason,
        )
    except email_settings.EmailSettingsError as exc:
        raise AppError(status_code=HTTP_422, code=exc.code, message=str(exc)) from exc
    await session.commit()
    return APIResponse(success=True, data=_view(config))


@router.post("/test", response_model=APIResponse[TestRead])
async def send_test_email(
    body: TestIn, session: Session, _admin: Admin, box: Box, sender: Sender
) -> APIResponse[TestRead]:
    """Send a test message with the saved settings to `to` (else the default recipients)."""
    now = time.monotonic()
    while _recent_tests and now - _recent_tests[0] > 60:
        _recent_tests.popleft()
    if len(_recent_tests) >= TEST_PER_MINUTE:
        raise AppError(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            code="TEST_RATE_LIMITED",
            message="Too many test emails; wait a minute",
        )
    _recent_tests.append(now)
    config = await email_settings.load(session)
    if not config.configured:
        raise AppError(
            status_code=HTTP_422,
            code="EMAIL_INCOMPLETE",
            message="Save an SMTP host and a From address first",
        )
    wanted = body.to if body.to else list(config.recipients)
    to = valid_recipients(wanted)
    if not to or len(to) != len([a for a in wanted if a.strip()]):
        raise AppError(
            status_code=HTTP_422,
            code="EMAIL_RECIPIENT",
            message="Give at least one valid address to send the test to",
        )
    password = ""
    started = time.monotonic()
    try:
        password = config.password(box)
        smtp = SmtpSettings.of(config.smtp_values(to), {"password": password})
        await sender.send(smtp, build_test_email(sender=smtp.sender, recipients=smtp.recipients))
        ok, detail = True, f"Test message sent to {', '.join(to)}"
    except DeliveryError as exc:
        ok, detail = False, safe_text(str(exc), [password])
    except SecretsUnavailableError:
        ok, detail = False, "The integrations key cannot open the saved password"
    return APIResponse(
        success=True,
        data=TestRead(ok=ok, detail=detail, latency_ms=int((time.monotonic() - started) * 1000)),
    )
