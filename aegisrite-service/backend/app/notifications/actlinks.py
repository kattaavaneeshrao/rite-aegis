"""Action links: Approve, Reject, Confirm resolved and Answer straight from a Teams card or email.

Teams' incoming webhooks can only open a link, so each actionable card carries buttons that open
`{console}/#/act/<token>`. The token is a short-lived (30 minutes), single-use Ed25519 JWS, signed
with the same key as the executor's action tokens (app.executor.signing) but with its own
audience, so neither kind passes for the other. It holds what the link does and to what, never
a decision: opening it shows a confirmation page, a signed-in person confirms there, and the normal
endpoint runs with that person's own session, role, recent sign-in and second-person checks. The
token's nonce is a row in `act_links`, claimed just before the action, so a link works once.

Nothing here acts: `mint` writes the nonce and signs, `read` checks a token, `claim` and `release`
take and give back its single use.
"""

import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.executor.signing import ISSUER, Signer, verify
from app.models.act_link import ActLink
from app.notifications import message as msg

AUDIENCE = "aegis-act-link"
LIFETIME_MINUTES = 30
_MAX_TOKEN_CHARS = 2048

# What a link does.
APPROVAL_APPROVE = "approval.approve"
APPROVAL_REJECT = "approval.reject"
CODE_FIX_APPROVE = "codefix.approve"
CODE_FIX_REJECT = "codefix.reject"
ENVIRONMENT_RESOLVED = "env.resolved"
QUESTION_ANSWER = "question.answer"
ACTIONS = (
    APPROVAL_APPROVE,
    APPROVAL_REJECT,
    CODE_FIX_APPROVE,
    CODE_FIX_REJECT,
    ENVIRONMENT_RESOLVED,
    QUESTION_ANSWER,
)
# The actions whose subject is an approval's id; the others' is the incident's id.
APPROVAL_ACTIONS = (APPROVAL_APPROVE, APPROVAL_REJECT)

# The buttons of each kind of message: (action, the button's words).
BUTTONS: dict[str, tuple[tuple[str, str], ...]] = {
    msg.APPROVAL_REQUESTED: ((APPROVAL_APPROVE, "Approve"), (APPROVAL_REJECT, "Reject")),
    msg.APPROVAL_ESCALATED: ((APPROVAL_APPROVE, "Approve"), (APPROVAL_REJECT, "Reject")),
    msg.CODE_FIX_NEEDED: ((CODE_FIX_APPROVE, "Approve code fix"), (CODE_FIX_REJECT, "Reject")),
    msg.ENVIRONMENT_ISSUE: ((ENVIRONMENT_RESOLVED, "Confirm resolved"),),
    msg.CODE_FIX_QUESTION: ((QUESTION_ANSWER, "Answer"),),
}


class ActLinkError(Exception):
    """A token that can't be used. `code` is stable and safe to show."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ActClaims:
    action: str
    subject: str
    incident_id: str
    nonce: str
    channel: str
    expires_at: datetime


def act_url(base_url: str, token: str) -> str | None:
    base = base_url.strip().rstrip("/")
    return f"{base}/#/act/{quote(token, safe='')}" if base else None


def subject_of(action: str, notice: msg.NoticeEvent) -> str | None:
    """What a button of this action is about, from the message's event; None if it has none."""
    if action in APPROVAL_ACTIONS:
        return notice.approval_id
    return notice.incident_id


async def mint(
    session: AsyncSession,
    signer: Signer,
    *,
    action: str,
    subject: str,
    incident_id: str,
    channel: str,
    now: datetime | None = None,
) -> str:
    """Write the link's nonce and sign its token. The caller commits."""
    issued = now or datetime.now(UTC)
    nonce = uuid.uuid4().hex
    expires = issued + timedelta(minutes=LIFETIME_MINUTES)
    session.add(
        ActLink(
            nonce=nonce,
            action=action,
            subject=subject,
            incident_id=uuid.UUID(incident_id),
            channel=channel,
            created_at=issued,
            expires_at=expires,
        )
    )
    return signer.sign(
        {
            "iss": ISSUER,
            "aud": AUDIENCE,
            "act": action,
            "sub": subject,
            "inc": incident_id,
            "via": channel,
            "jti": nonce,
            "iat": int(issued.timestamp()),
            "exp": int(expires.timestamp()),
        }
    )


def read(token: str, signer: Signer, *, now: float | None = None) -> ActClaims:
    """Check a token's signature, audience, kind of action and expiry; raise `ActLinkError`
    (`ACT_LINK_INVALID` or `ACT_LINK_EXPIRED`) when it fails any of them."""
    token = token.strip()
    if not token or len(token) > _MAX_TOKEN_CHARS:
        raise _invalid()
    try:
        claims = verify(token, {"keys": [signer.public_jwk()]})
    except (ValueError, KeyError, TypeError) as exc:
        raise _invalid() from exc
    if claims.get("iss") != ISSUER or claims.get("aud") != AUDIENCE:
        raise _invalid()
    fields = [claims.get(k) for k in ("act", "sub", "inc", "jti", "via")]
    expires = claims.get("exp")
    if (
        not all(isinstance(f, str) and f for f in fields)
        or not isinstance(expires, int)
        or isinstance(expires, bool)
        or claims["act"] not in ACTIONS
    ):
        raise _invalid()
    if (now if now is not None else time.time()) >= expires:
        raise ActLinkError(
            "ACT_LINK_EXPIRED", "This link has expired (they last 30 minutes). Open the incident."
        )
    return ActClaims(
        action=claims["act"],
        subject=claims["sub"],
        incident_id=claims["inc"],
        nonce=claims["jti"],
        channel=claims["via"],
        expires_at=datetime.fromtimestamp(expires, UTC),
    )


async def is_unused(session: AsyncSession, claims: ActClaims) -> bool:
    row = await session.get(ActLink, claims.nonce)
    return row is not None and row.used_at is None and row.action == claims.action


async def claim(
    session: AsyncSession, claims: ActClaims, *, by: str, now: datetime | None = None
) -> bool:
    """Take the link's single use. False when it was used already, or its nonce is not ours."""
    taken = await session.scalar(
        update(ActLink)
        .where(
            ActLink.nonce == claims.nonce,
            ActLink.action == claims.action,
            ActLink.subject == claims.subject,
            ActLink.used_at.is_(None),
        )
        .values(used_at=now or datetime.now(UTC), used_by=by)
        .returning(ActLink.nonce)
    )
    await session.commit()
    return taken is not None


async def release(session: AsyncSession, claims: ActClaims) -> None:
    """Give the single use back, after the action was refused (nothing was done)."""
    await session.execute(
        update(ActLink).where(ActLink.nonce == claims.nonce).values(used_at=None, used_by=None)
    )
    await session.commit()


def used_error() -> ActLinkError:
    return ActLinkError(
        "ACT_LINK_USED", "This link was already used. Open the incident to see what happened."
    )


def _invalid() -> ActLinkError:
    return ActLinkError("ACT_LINK_INVALID", "This link isn't valid. Open the incident instead.")


def as_claims_dict(claims: ActClaims) -> dict[str, Any]:
    return {
        "action": claims.action,
        "subject": claims.subject,
        "incident_id": claims.incident_id,
        "channel": claims.channel,
    }
