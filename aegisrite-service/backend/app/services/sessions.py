"""Console sign-in sessions, kept in Redis (TRD 16.1, 12.1; decisions E3 revised, E4).

The browser holds one cookie: a random 256-bit session id, HttpOnly, Secure and SameSite=Lax.
Redis holds the session under the id's SHA-256 hash, so reading Redis can't sign anyone in.
Password sign-in and Entra sign-in both create sessions here, so expiry, CSRF and fresh sign-in
behave the same with either.

- Expiry (BR-AUTH-05): 30 minutes idle, sliding at most once a minute, and 12 hours absolute.
  Redis deletes each session by itself an hour after its absolute limit, and an hour after it
  is ended (signed out, replaced, expired), so nothing needs cleaning up.
- CSRF: requests that change something must send X-CSRF-Token, an HMAC of the session id.
  Another site's page can't read it, because it can't read the cookie or /auth/session.
- Fresh sign-in (BR-AUTH-06): `auth_time` is the last full sign-in; sensitive commands need it
  within STEP_UP_MINUTES.

If Redis can't be reached, sign-in fails closed: the API answers 503 and lets nobody in.

An Entra session also carries the person's directory profile (in the session hash) and photo
(under its own key, base64, so the hot path never loads it); both go when the session goes
(console plan C1).
"""

import base64
import hashlib
import hmac
import json
import secrets
import uuid
from collections.abc import Awaitable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, TypeVar, cast

from fastapi import status
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.config import settings
from app.core.errors import AppError
from app.services.directory import Photo

# The __Host- prefix makes browsers refuse the cookie unless it is Secure, host-only and
# path=/, so no other site or path can set or shadow it.
SESSION_COOKIE = "__Host-aegis_session" if settings.session_cookie_secure else "aegis_session"
CSRF_HEADER = "X-CSRF-Token"
# The console marks requests it makes on its own, such as polling, so they don't keep an idle
# session alive (BR-AUTH-05 is about the person being idle).
BACKGROUND_HEADER = "X-Aegis-Background"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
SLIDE_EVERY = timedelta(minutes=1)
# How long an ended session is kept, so its cookie gets "expired" or "not signed in" rather
# than looking unknown, before Redis deletes it.
KEEP_ENDED = timedelta(hours=1)
KEY_PREFIX = "aegis:session:"
USER_PREFIX = "aegis:user-sessions:"
PHOTO_PREFIX = "aegis:session-photo:"

Provider = Literal["password", "entra"]
ResolveProblem = Literal["unknown", "revoked", "expired"]


def new_session_id() -> str:
    return secrets.token_urlsafe(32)


def hash_session_id(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def session_key(raw: str) -> str:
    return KEY_PREFIX + hash_session_id(raw)


def user_key(email: str) -> str:
    return USER_PREFIX + email.lower()


def photo_key(raw: str) -> str:
    return PHOTO_PREFIX + hash_session_id(raw)


def csrf_token_for(raw: str) -> str:
    return hmac.new(
        settings.session_secret.encode(), f"csrf:{raw}".encode(), hashlib.sha256
    ).hexdigest()


def csrf_matches(raw: str, presented: str | None) -> bool:
    return presented is not None and hmac.compare_digest(csrf_token_for(raw), presented)


def cookie_settings() -> dict[str, object]:
    """Options for Response.set_cookie / delete_cookie."""
    return {
        "httponly": True,
        "secure": settings.session_cookie_secure,
        "samesite": "lax",
        "path": "/",
    }


@dataclass(frozen=True)
class StoredSession:
    id: uuid.UUID
    provider: Provider
    subject: str
    email: str
    name: str
    roles: list[str]
    auth_time: datetime
    created_at: datetime
    last_seen_at: datetime
    idle_expires_at: datetime
    absolute_expires_at: datetime
    revoked_at: datetime | None = None
    # signed_out, expired, replaced (a new sign-in in the same browser) or revoked.
    revoked_reason: str | None = None
    # The directory profile read at an Entra sign-in (DirectoryProfile.to_dict()), if any.
    profile: dict[str, Any] | None = None

    def to_hash(self) -> dict[str, str]:
        fields = {
            "id": str(self.id),
            "provider": self.provider,
            "subject": self.subject,
            "email": self.email,
            "name": self.name,
            "roles": json.dumps(self.roles),
            "auth_time": self.auth_time.isoformat(),
            "created_at": self.created_at.isoformat(),
            "last_seen_at": self.last_seen_at.isoformat(),
            "idle_expires_at": self.idle_expires_at.isoformat(),
            "absolute_expires_at": self.absolute_expires_at.isoformat(),
        }
        if self.revoked_at is not None:
            fields["revoked_at"] = self.revoked_at.isoformat()
        if self.revoked_reason is not None:
            fields["revoked_reason"] = self.revoked_reason
        if self.profile is not None:
            fields["profile"] = json.dumps(self.profile, separators=(",", ":"))
        return fields

    @classmethod
    def from_hash(cls, fields: dict[str, str]) -> "StoredSession | None":
        """None for a hash that isn't a whole session (for example one Redis was deleting)."""
        try:
            provider = fields["provider"]
            if provider not in ("password", "entra"):
                return None
            revoked_at = fields.get("revoked_at")
            profile = json.loads(fields["profile"]) if fields.get("profile") else None
            return cls(
                id=uuid.UUID(fields["id"]),
                provider=provider,  # type: ignore[arg-type]  # checked above
                subject=fields["subject"],
                email=fields["email"],
                name=fields["name"],
                roles=list(json.loads(fields["roles"])),
                auth_time=datetime.fromisoformat(fields["auth_time"]),
                created_at=datetime.fromisoformat(fields["created_at"]),
                last_seen_at=datetime.fromisoformat(fields["last_seen_at"]),
                idle_expires_at=datetime.fromisoformat(fields["idle_expires_at"]),
                absolute_expires_at=datetime.fromisoformat(fields["absolute_expires_at"]),
                revoked_at=datetime.fromisoformat(revoked_at) if revoked_at else None,
                revoked_reason=fields.get("revoked_reason"),
                profile=profile if isinstance(profile, dict) else None,
            )
        except (KeyError, ValueError, TypeError):
            return None


@dataclass(frozen=True)
class Resolved:
    session: StoredSession | None
    problem: ResolveProblem | None


def _unavailable(exc: RedisError) -> AppError:
    return AppError(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        code="SESSIONS_UNAVAILABLE",
        message="Sign-in is unavailable right now; try again shortly",
        details={"error": type(exc).__name__},
    )


def _ms(moment: datetime) -> int:
    return int(moment.timestamp() * 1000)


T = TypeVar("T")


async def _done(result: Awaitable[T] | T) -> T:
    """redis-py types some commands as "a value or an awaitable"; its asyncio client always
    returns the awaitable."""
    return await cast(Awaitable[T], result)


class SessionStore:
    """Creates, reads, slides and ends sessions in Redis."""

    def __init__(self, redis: Redis) -> None:
        self.redis = redis

    async def create(
        self,
        *,
        provider: Provider,
        subject: str,
        email: str,
        name: str,
        roles: list[str],
        auth_time: datetime,
        replaces: str | None = None,
        profile: dict[str, Any] | None = None,
        photo: Photo | None = None,
    ) -> tuple[str, StoredSession]:
        """Start a session. Returns the raw id for the cookie, and the session. A session
        already in this browser (`replaces`) is ended. An Entra sign-in passes the person's
        directory `profile` and `photo`, kept for as long as the session."""
        raw = new_session_id()
        now = datetime.now(UTC)
        absolute = now + timedelta(hours=settings.session_absolute_hours)
        session = StoredSession(
            id=uuid.uuid4(),
            provider=provider,
            subject=subject,
            email=email,
            name=name,
            roles=roles,
            auth_time=auth_time,
            created_at=now,
            last_seen_at=now,
            idle_expires_at=min(now + timedelta(minutes=settings.session_idle_minutes), absolute),
            absolute_expires_at=absolute,
            profile=profile,
        )
        key, index = session_key(raw), user_key(email)
        gone_at = _ms(absolute + KEEP_ENDED)
        try:
            async with self.redis.pipeline(transaction=True) as pipe:
                pipe.hset(key, mapping=session.to_hash())
                pipe.pexpireat(key, gone_at)
                pipe.sadd(index, hash_session_id(raw))
                pipe.pexpireat(index, gone_at)
                if photo is not None:
                    encoded = json.dumps(
                        {
                            "type": photo.content_type,
                            "data": base64.b64encode(photo.data).decode("ascii"),
                        }
                    )
                    pipe.set(photo_key(raw), encoded, pxat=gone_at)
                await pipe.execute()
            if replaces:
                await self._end(session_key(replaces), "replaced", now)
        except RedisError as exc:
            raise _unavailable(exc) from exc
        return raw, session

    async def resolve(self, raw: str, *, slide: bool = True) -> Resolved:
        """The live session for a cookie, sliding its idle expiry unless `slide` is False (the
        console's background polling doesn't count as activity); or why there is none. A
        session found expired is ended here, so its expiry is reported once."""
        key = session_key(raw)
        now = datetime.now(UTC)
        try:
            session = StoredSession.from_hash(await _done(self.redis.hgetall(key)))
            if session is None:
                return Resolved(None, "unknown")
            if session.revoked_at is not None:
                return Resolved(session, "revoked")
            if now >= session.idle_expires_at or now >= session.absolute_expires_at:
                ended = await self._end(key, "expired", now)
                return Resolved(session, "expired" if ended else "revoked")
            if slide and now - session.last_seen_at >= SLIDE_EVERY:
                session = replace(
                    session,
                    last_seen_at=now,
                    idle_expires_at=min(
                        now + timedelta(minutes=settings.session_idle_minutes),
                        session.absolute_expires_at,
                    ),
                )
                await self._update(
                    key,
                    {
                        "last_seen_at": session.last_seen_at.isoformat(),
                        "idle_expires_at": session.idle_expires_at.isoformat(),
                    },
                )
        except RedisError as exc:
            raise _unavailable(exc) from exc
        return Resolved(session, None)

    async def step_up(self, raw: str) -> StoredSession | None:
        """Record a fresh sign-in in this session (a password sign-in's "Confirm it's you")."""
        resolved = await self.resolve(raw, slide=False)
        if resolved.session is None or resolved.problem is not None:
            return None
        now = datetime.now(UTC)
        session = replace(
            resolved.session,
            auth_time=now,
            last_seen_at=now,
            idle_expires_at=min(
                now + timedelta(minutes=settings.session_idle_minutes),
                resolved.session.absolute_expires_at,
            ),
        )
        try:
            await self._update(
                session_key(raw),
                {
                    "auth_time": session.auth_time.isoformat(),
                    "last_seen_at": session.last_seen_at.isoformat(),
                    "idle_expires_at": session.idle_expires_at.isoformat(),
                },
            )
        except RedisError as exc:
            raise _unavailable(exc) from exc
        return session

    async def photo(self, raw: str) -> Photo | None:
        """The directory photo of a live session, if it has one."""
        resolved = await self.resolve(raw, slide=False)
        if resolved.session is None or resolved.problem is not None:
            return None
        try:
            stored = await self.redis.get(photo_key(raw))
        except RedisError as exc:
            raise _unavailable(exc) from exc
        if not stored:
            return None
        try:
            body = json.loads(stored)
            return Photo(content_type=str(body["type"]), data=base64.b64decode(body["data"]))
        except (KeyError, ValueError, TypeError):
            return None

    async def revoke(self, raw: str, reason: str) -> bool:
        try:
            return await self._end(session_key(raw), reason, datetime.now(UTC))
        except RedisError as exc:
            raise _unavailable(exc) from exc

    async def revoke_all(self, email: str, reason: str = "revoked") -> int:
        """End every live session of one person (an Admin's "sign out everywhere")."""
        now = datetime.now(UTC)
        ended = 0
        try:
            for hashed in await _done(self.redis.smembers(user_key(email))):
                key = KEY_PREFIX + hashed
                if await self.redis.exists(key) and await self._end(key, reason, now):
                    ended += 1
        except RedisError as exc:
            raise _unavailable(exc) from exc
        return ended

    async def _end(self, key: str, reason: str, now: datetime) -> bool:
        """Mark a session ended, once, and let Redis delete it after KEEP_ENDED. Returns
        whether this call ended it."""
        first = bool(await _done(self.redis.hsetnx(key, "revoked_at", now.isoformat())))
        if first:
            await _done(self.redis.hset(key, "revoked_reason", reason))
        await self._keep_at_most(key, KEEP_ENDED)
        # An ended session's photo isn't shown again; it goes now.
        await self.redis.delete(PHOTO_PREFIX + key.removeprefix(KEY_PREFIX))
        return first

    async def _update(self, key: str, fields: dict[str, str]) -> None:
        await _done(self.redis.hset(key, mapping=fields))
        # If Redis deleted the session meanwhile, the write made a partial hash, which reads
        # as unknown; make sure it goes too.
        if await self.redis.pttl(key) == -1:
            await self.redis.pexpire(key, int(KEEP_ENDED.total_seconds() * 1000))

    async def _keep_at_most(self, key: str, keep: timedelta) -> None:
        keep_ms = int(keep.total_seconds() * 1000)
        remaining = await self.redis.pttl(key)
        if remaining == -1 or remaining > keep_ms:
            await self.redis.pexpire(key, keep_ms)


def is_fresh(auth_time: datetime | None, *, now: datetime | None = None) -> bool:
    """Whether a sign-in is recent enough for a sensitive command (BR-AUTH-06)."""
    if auth_time is None:
        return False
    moment = now or datetime.now(UTC)
    return moment - auth_time <= timedelta(minutes=settings.step_up_minutes)
