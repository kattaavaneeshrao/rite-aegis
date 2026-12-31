"""Who may call Aegis as the SDLC service: a signed, body-bound, single-use token.

Reusable by every route the service calls (contracts/sdlc-service.v1.yaml). The API is two
FastAPI dependencies and one value:

    from app.sdlc.auth import SdlcEventRequest, SdlcRequest

    @router.post("/something")
    async def something(call: SdlcRequest) -> ...:
        call.body    # the exact bytes the token vouches for; parse these, not a second read
        call.claims  # iss, aud, jti, iat, exp, kid of the verified token

- `SdlcRequest` (`verified_sdlc_request`) is for every route but the events receiver: the token's
  `jti` is stored and may not be used again.
- `SdlcEventRequest` (`verified_sdlc_event`) is for the events receiver only: an event's `jti` is
  its `event_id`, and a retried delivery carries the same one, so the `jti` is *not* consumed
  here. The receiver dedupes on `call.claims.jti`.

A route that uses either must not declare a body parameter: FastAPI would read the whole body
before the size limit is applied. Take `call.body` and validate it yourself.

Everything is checked before a handler runs, and each refusal is an `AppError` with a stable
lower-case code (the contract lists them): 401 for a token that is wrong (`malformed`, `bad_alg`,
`unknown_kid`, `bad_signature`, `wrong_issuer`, `wrong_audience`, `expired`, `not_yet_valid`,
`lifetime_too_long`, `body_mismatch`, `replayed`), 413 `body_too_large`, and 503 `jwks_unavailable`
or `store_unavailable` when Aegis cannot decide (the caller retries with a new token). Nothing
about keys or claims is in a message; the token and the body are never logged.
"""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from typing import Annotated, Protocol

from fastapi import Depends, Request, status
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.config import settings
from app.core.errors import AppError
from app.core.redis import get_redis
from app.sdlc.jwks import HttpJwksSource, JwksSource, JwksUnavailableError
from app.sdlc.jws import Claims, TokenError, verify_token

logger = logging.getLogger(__name__)

REPLAY_KEY_PREFIX = "sdlc:jti:"
# "Content Too Large": Starlette renamed its constant; the number is the same in every version.
HTTP_413 = 413


class StoreUnavailableError(Exception):
    """Redis did not answer, so single use cannot be decided."""


class ReplayStore(Protocol):
    """Remembers the `jti`s that were used, until their tokens could no longer verify."""

    async def claim(self, jti: str, ttl_seconds: int) -> bool:
        """Record `jti`. True if it was new, False if it was already used (a replay).

        Raises:
            StoreUnavailableError: If the store did not answer.
        """
        ...


class RedisReplayStore:
    """`SET key NX EX ttl`: the one command decides atomically, so two concurrent uses of one
    token cannot both pass, and Redis forgets the key once the token has expired."""

    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    async def claim(self, jti: str, ttl_seconds: int) -> bool:
        try:
            stored = await self._redis.set(
                f"{REPLAY_KEY_PREFIX}{jti}", "1", nx=True, ex=ttl_seconds
            )
        except (RedisError, OSError, TimeoutError) as exc:
            raise StoreUnavailableError(type(exc).__name__) from exc
        return bool(stored)


@dataclass(frozen=True)
class VerifiedRequest:
    """A request whose token passed every check.

    Attributes:
        claims: The verified token's claims.
        body: The exact request body the token's `bh` covers (empty for a GET).
    """

    claims: Claims
    body: bytes


def _unauthorized(code: str) -> AppError:
    # the code names the failed check, never anything about keys or claims
    return AppError(
        status_code=status.HTTP_401_UNAUTHORIZED, code=code, message="Authentication failed"
    )


class SdlcTokenVerifier:
    """Checks a request's token against the service's key set. One per process.

    Args:
        source: Where the service's key set comes from.
        replay: The store of used `jti`s.
        issuer: The `iss` accepted.
        audience: The `aud` required.
        skew: The clock difference tolerated, in seconds.
        max_lifetime: The longest `exp - iat` accepted, in seconds.
        max_body_bytes: The largest body read; a larger one is refused before anything else.
        clock: The time in Unix seconds; tests replace it.
    """

    def __init__(
        self,
        *,
        source: JwksSource,
        replay: ReplayStore,
        issuer: str,
        audience: str,
        skew: int,
        max_lifetime: int,
        max_body_bytes: int,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._source = source
        self._replay = replay
        self._issuer = issuer
        self._audience = audience
        self._skew = skew
        self._max_lifetime = max_lifetime
        self._max_body_bytes = max_body_bytes
        self._clock = clock

    async def verify(self, request: Request, *, consume_jti: bool) -> VerifiedRequest:
        """Check the request and return what it vouches for.

        Raises:
            AppError: 401, 413 or 503 with the code of the first check that failed.
        """
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            raise _unauthorized("malformed")
        body = await self._read_body(request)
        claims = await self._claims(token.strip(), body)
        if consume_jti:
            await self._consume(claims)
        return VerifiedRequest(claims=claims, body=body)

    async def _read_body(self, request: Request) -> bytes:
        limit = self._max_body_bytes
        declared = request.headers.get("content-length", "")
        if declared.isdecimal() and int(declared) > limit:
            raise self._too_large()
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > limit:
                raise self._too_large()
        return bytes(body)

    def _too_large(self) -> AppError:
        return AppError(
            status_code=HTTP_413,
            code="body_too_large",
            message=f"The request body is over {self._max_body_bytes} bytes",
        )

    async def _claims(self, token: str, body: bytes) -> Claims:
        try:
            try:
                return self._check(token, await self._source.get(), body)
            except TokenError as exc:
                if exc.code != "unknown_kid":
                    raise
            # a key may have been rotated since the set was fetched: one fresh look
            return self._check(token, await self._source.get(refresh=True), body)
        except TokenError as exc:
            raise _unauthorized(exc.code) from exc
        except JwksUnavailableError as exc:
            logger.warning("SDLC key set unavailable: %s", exc)
            raise AppError(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                code="jwks_unavailable",
                message="The SDLC service's keys could not be fetched; try again",
            ) from exc

    def _check(self, token: str, jwks: dict[str, object], body: bytes) -> Claims:
        return verify_token(
            token,
            jwks,
            issuer=self._issuer,
            audience=self._audience,
            body=body,
            max_lifetime=self._max_lifetime,
            skew=self._skew,
            now=self._clock(),
        )

    async def _consume(self, claims: Claims) -> None:
        # kept until the token could no longer verify (exp plus the skew), so a replay inside that
        # window is still caught; at least a second so the key never lives forever or not at all
        ttl = max(int(claims.exp - self._clock()) + self._skew + 1, 1)
        try:
            new = await self._replay.claim(claims.jti, ttl)
        except StoreUnavailableError as exc:
            logger.warning("SDLC replay store unavailable: %s", exc)
            raise store_unavailable() from exc
        if not new:
            raise _unauthorized("replayed")


def store_unavailable() -> AppError:
    """The error for a Redis that did not answer where Aegis cannot decide without it."""
    return AppError(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        code="store_unavailable",
        message="Aegis cannot check this request right now; try again",
    )


@lru_cache(maxsize=1)
def _jwks_source() -> JwksSource:
    return HttpJwksSource(
        settings.sdlc_inbound_jwks_url,
        production=settings.is_production,
        ttl_seconds=settings.sdlc_inbound_jwks_cache_seconds,
    )


def get_jwks_source() -> JwksSource:
    """The service's key set, fetched once and kept; tests replace it."""
    return _jwks_source()


def get_replay_store() -> ReplayStore:
    """Used `jti`s, in Redis; tests replace it."""
    return RedisReplayStore(get_redis())


def get_sdlc_verifier(
    source: Annotated[JwksSource, Depends(get_jwks_source)],
    replay: Annotated[ReplayStore, Depends(get_replay_store)],
) -> SdlcTokenVerifier:
    """The verifier, built from the settings. Tests replace it to fix the clock."""
    return SdlcTokenVerifier(
        source=source,
        replay=replay,
        issuer=settings.sdlc_inbound_issuer_id,
        audience=settings.sdlc_inbound_audience_id,
        skew=settings.sdlc_inbound_skew_seconds,
        max_lifetime=settings.sdlc_inbound_max_lifetime_seconds,
        max_body_bytes=settings.sdlc_inbound_max_body_bytes,
    )


Verifier = Annotated[SdlcTokenVerifier, Depends(get_sdlc_verifier)]


async def verified_sdlc_request(request: Request, verifier: Verifier) -> VerifiedRequest:
    """Dependency: a request signed by the SDLC service, its `jti` used up. See the module doc."""
    return await verifier.verify(request, consume_jti=True)


async def verified_sdlc_event(request: Request, verifier: Verifier) -> VerifiedRequest:
    """Dependency for the events receiver: as `verified_sdlc_request`, but the `jti` (the
    `event_id`) is not consumed, so a retried delivery is let through to be deduped on it."""
    return await verifier.verify(request, consume_jti=False)


SdlcRequest = Annotated[VerifiedRequest, Depends(verified_sdlc_request)]
SdlcEventRequest = Annotated[VerifiedRequest, Depends(verified_sdlc_event)]
