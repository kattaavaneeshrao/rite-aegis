"""Sending: a card to a Teams webhook, a message through an SMTP server.

Both follow the Test button's rules (app.integrations.testers): the address is checked as typed
and again after DNS resolution (app.integrations.addresses), Teams needs https, and nothing is
followed or retried here. Every failure is a `DeliveryError` whose text is one plain sentence
that holds no secret and no webhook address, so it can be stored, logged and shown.
"""

import asyncio
import logging
import re
import smtplib
import ssl
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.integrations.addresses import check_resolved, check_url
from app.notifications.message import valid_recipients

TEAMS_TIMEOUT_SECONDS = 10.0
EMAIL_TIMEOUT_SECONDS = 15.0
_URL = re.compile(r"\b[a-zA-Z][a-zA-Z0-9+.-]*://\S+")
_ERROR_LENGTH = 300

# httpx logs every request's full address at INFO, and a Teams webhook's address is a secret:
# this holds wherever the sender runs (the Celery worker doesn't use the API's logging setup).
logging.getLogger("httpx").setLevel(logging.WARNING)


class DeliveryError(Exception):
    """A message that couldn't be sent. The text is safe to store, log and show."""


def safe_text(text: str, secrets: Iterable[str] = ()) -> str:
    """`text` on one line, without any address (https://...) or secret value in it."""
    for secret in secrets:
        if len(secret) >= 4:
            text = text.replace(secret, "***")
    return _URL.sub("<address>", " ".join(text.split()))[:_ERROR_LENGTH]


class TeamsSender:
    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        resolve: Callable[[str], str | None] = check_resolved,
        timeout: float = TEAMS_TIMEOUT_SECONDS,
    ) -> None:
        self._transport = transport
        self._resolve = resolve
        self._timeout = timeout

    async def post(self, webhook: str, payload: dict[str, Any]) -> None:
        """Post `payload` to the webhook; anything but a 2xx answer is a `DeliveryError`."""
        webhook = webhook.strip()
        if not webhook:
            raise DeliveryError("The box has no webhook address")
        if not webhook.startswith("https://"):
            raise DeliveryError("The webhook address must start with https://")
        refused = check_url(webhook)
        host = urlsplit(webhook).hostname or ""
        if refused is None:
            refused = await asyncio.to_thread(self._resolve, host)
        if refused:
            raise DeliveryError(safe_text(refused, [webhook]))
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout, transport=self._transport, follow_redirects=False
            ) as client:
                answer = await client.post(webhook, json=payload)
        except httpx.TimeoutException as exc:
            raise DeliveryError(f"Teams did not answer within {self._timeout:.0f} s") from exc
        except httpx.InvalidURL as exc:
            raise DeliveryError("The webhook address isn't a valid address") from exc
        except httpx.HTTPError as exc:
            raise DeliveryError(f"Couldn't reach Teams ({type(exc).__name__})") from exc
        if not 200 <= answer.status_code < 300:
            raise DeliveryError(f"Teams refused the card (HTTP {answer.status_code})")


@dataclass(frozen=True)
class SmtpSettings:
    host: str
    port: int
    security: str  # STARTTLS, TLS or None
    sender: str
    recipients: list[str]
    username: str = ""
    password: str = ""

    @classmethod
    def of(cls, values: dict[str, Any], secrets: dict[str, str]) -> "SmtpSettings":
        host = str(values.get("host") or "").strip()
        sender = str(values.get("sender") or "").strip()
        try:
            port = int(float(values.get("port") or 0))
        except (TypeError, ValueError):
            port = 0
        if not host or not port:
            raise DeliveryError("The box has no SMTP host or port")
        if not sender:
            raise DeliveryError("The box has no From address")
        recipients = valid_recipients(values.get("recipients"))
        if not recipients:
            raise DeliveryError("The box has no To address")
        return cls(
            host=host,
            port=port,
            security=str(values.get("security") or "STARTTLS"),
            sender=sender,
            recipients=recipients,
            username=str(values.get("username") or ""),
            password=secrets.get("password", ""),
        )


def _deliver(settings: SmtpSettings, message: EmailMessage, timeout: float) -> None:
    """Blocking: connect, secure, sign in when given a user and password, send."""
    context = ssl.create_default_context()
    client: smtplib.SMTP
    if settings.security == "TLS":
        client = smtplib.SMTP_SSL(settings.host, settings.port, timeout=timeout, context=context)
    else:
        client = smtplib.SMTP(settings.host, settings.port, timeout=timeout)
    with client:
        if settings.security == "STARTTLS":
            client.ehlo()
            client.starttls(context=context)
            client.ehlo()
        if settings.username and settings.password:
            client.login(settings.username, settings.password)
        client.send_message(message, from_addr=settings.sender, to_addrs=settings.recipients)


class EmailSender:
    def __init__(
        self,
        *,
        resolve: Callable[[str], str | None] = check_resolved,
        timeout: float = EMAIL_TIMEOUT_SECONDS,
    ) -> None:
        self._resolve = resolve
        self._timeout = timeout

    async def send(self, settings: SmtpSettings, message: EmailMessage) -> None:
        """Send `message` through the box's SMTP server; failures are `DeliveryError`s."""
        problem = await asyncio.to_thread(self._resolve, settings.host)
        if problem:
            raise DeliveryError(safe_text(problem, [settings.password]))
        try:
            await asyncio.wait_for(
                asyncio.to_thread(_deliver, settings, message, self._timeout), self._timeout + 5
            )
        except smtplib.SMTPAuthenticationError as exc:
            raise DeliveryError("The SMTP server refused the user name or password") from exc
        except smtplib.SMTPRecipientsRefused as exc:
            raise DeliveryError("The SMTP server refused the To addresses") from exc
        except smtplib.SMTPSenderRefused as exc:
            raise DeliveryError("The SMTP server refused the From address") from exc
        except smtplib.SMTPResponseException as exc:
            raise DeliveryError(f"The SMTP server answered {exc.smtp_code}") from exc
        except smtplib.SMTPException as exc:
            raise DeliveryError(f"SMTP failed ({type(exc).__name__})") from exc
        except ssl.SSLError as exc:
            raise DeliveryError("The secure connection to the SMTP server failed") from exc
        except TimeoutError as exc:
            raise DeliveryError(f"No answer within {self._timeout:.0f} s") from exc
        except OSError as exc:
            raise DeliveryError(f"Couldn't connect: {exc.strerror or type(exc).__name__}") from exc
