"""Throttles on the unauthenticated credential endpoints (password sign-in, set-password links).

Attempts are counted in Redis per client address and across everyone, in one-minute windows;
over either limit the answer is 429 with Retry-After. The per-account lock (services.people)
stays as it is. If Redis can't be reached the endpoint answers 503, like sessions do, so an
outage never turns the throttle off.
"""

import time
from collections.abc import Callable

from fastapi import Request, status
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.config import settings
from app.core.errors import AppError

WINDOW_SECONDS = 60
KEY_PREFIX = "throttle:"


def client_address(request: Request) -> str:
    """The client's address. With TRUSTED_PROXY_HOPS proxies in front, the entry that many from
    the right of X-Forwarded-For (the proxy appends the address it saw); never an entry the
    client could have written itself. With none, the connection's own address."""
    hops = settings.trusted_proxy_hops
    if hops > 0:
        parts = [p.strip() for p in request.headers.get("x-forwarded-for", "").split(",")]
        parts = [p for p in parts if p]
        if len(parts) >= hops:
            return parts[-hops][:64]
    return request.client.host if request.client else "unknown"


class CredentialThrottle:
    """Counts attempts per address and overall for one kind of endpoint (`scope`)."""

    def __init__(
        self,
        redis: Redis,
        *,
        per_ip: int,
        overall: int,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._redis = redis
        self._per_ip = per_ip
        self._overall = overall
        self._clock = clock

    async def take(self, scope: str, address: str) -> None:
        """Count one attempt. Raises 429 over a limit, 503 when Redis doesn't answer."""
        now = self._clock()
        window = int(now // WINDOW_SECONDS)
        ip_key = f"{KEY_PREFIX}{scope}:ip:{address}:{window}"
        all_key = f"{KEY_PREFIX}{scope}:all:{window}"
        try:
            async with self._redis.pipeline(transaction=True) as pipe:
                pipe.incr(ip_key)
                pipe.expire(ip_key, WINDOW_SECONDS * 2)
                pipe.incr(all_key)
                pipe.expire(all_key, WINDOW_SECONDS * 2)
                done = await pipe.execute()
        except (RedisError, OSError, TimeoutError) as exc:
            raise AppError(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                code="SESSIONS_UNAVAILABLE",
                message="Sign-in is unavailable right now; try again shortly",
                details={"error": type(exc).__name__},
            ) from exc
        if int(done[0]) > self._per_ip or int(done[2]) > self._overall:
            wait = max(int((window + 1) * WINDOW_SECONDS - now), 1)
            raise AppError(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                code="TOO_MANY_ATTEMPTS",
                message="Too many attempts; try again in a minute",
                headers={"Retry-After": str(wait)},
            )
