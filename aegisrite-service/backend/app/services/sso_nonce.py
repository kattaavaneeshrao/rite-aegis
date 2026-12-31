"""One-time nonces for the console's browser Microsoft sign-in, and ID-token replay protection.

The nonce is made here, kept in Redis for a few minutes and tied to a signed pre-login cookie,
so the browser cannot choose it: a stolen ID token is useless from another machine because that
machine has neither the cookie nor the nonce. Each nonce works once, and each ID token is
remembered until it expires so it cannot be used twice.
"""

import hashlib
import hmac
import secrets
from datetime import UTC, datetime

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.config import settings
from app.services.oidc import SignInError
from app.services.sessions import _done, _unavailable

# The __Host- prefix makes browsers refuse the cookie unless it is Secure, host-only and path=/.
SSO_COOKIE = "__Host-aegis_sso" if settings.session_cookie_secure else "aegis_sso"
SSO_LIFETIME_SECONDS = 600
NONCE_PREFIX = "aegis:sso-nonce:"
USED_PREFIX = "aegis:sso-used:"


def _sign(handle: str) -> str:
    return hmac.new(
        settings.session_secret.encode(), f"sso:{handle}".encode(), hashlib.sha256
    ).hexdigest()


def _handle_from(cookie: str | None) -> str | None:
    if not cookie or "." not in cookie:
        return None
    handle, signature = cookie.rsplit(".", 1)
    return handle if hmac.compare_digest(_sign(handle), signature) else None


async def start(redis: Redis) -> tuple[str, str]:
    """A fresh nonce, and the signed cookie value that lets this browser (only) use it."""
    handle, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    try:
        await _done(redis.set(f"{NONCE_PREFIX}{handle}", nonce, ex=SSO_LIFETIME_SECONDS))
    except RedisError as exc:
        raise _unavailable(exc) from exc
    return nonce, f"{handle}.{_sign(handle)}"


async def take_nonce(redis: Redis, cookie: str | None) -> str:
    """The nonce this browser was given, removed so it works once."""
    handle = _handle_from(cookie)
    if handle is None:
        raise SignInError(
            "SSO_START_MISSING",
            "This sign-in did not start from this browser; reload the console and try again",
        )
    try:
        nonce = await _done(redis.getdel(f"{NONCE_PREFIX}{handle}"))
    except RedisError as exc:
        raise _unavailable(exc) from exc
    if not nonce:
        raise SignInError(
            "SSO_NONCE_EXPIRED", "The sign-in took too long or was already used; please try again"
        )
    return str(nonce)


def check_fresh(claims: dict[str, object]) -> None:
    """Refuse an ID token Entra issued longer ago than SSO_ID_TOKEN_MAX_AGE_SECONDS."""
    iat = claims.get("iat")
    if not isinstance(iat, int | float):
        raise SignInError("ID_TOKEN_STALE", "The ID token has no issue time")
    if datetime.now(UTC).timestamp() - iat > settings.sso_id_token_max_age_seconds:
        raise SignInError("ID_TOKEN_STALE", "The ID token is too old; please sign in again")


async def mark_used(redis: Redis, id_token: str, claims: dict[str, object]) -> None:
    """Remember this ID token until it expires; a second use is refused."""
    key = USED_PREFIX + hashlib.sha256(id_token.encode()).hexdigest()
    exp = claims.get("exp")
    ttl = 3600
    if isinstance(exp, int | float):
        ttl = max(int(exp - datetime.now(UTC).timestamp()), 1) + 60
    try:
        first = await _done(redis.set(key, "1", ex=ttl, nx=True))
    except RedisError as exc:
        raise _unavailable(exc) from exc
    if not first:
        raise SignInError("ID_TOKEN_REPLAYED", "This ID token was already used to sign in")
