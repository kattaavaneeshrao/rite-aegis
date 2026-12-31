"""How many model calls each SDLC agent may make in a minute (`SDLC_LLM_CALLS_PER_MINUTE`).

A fixed one-minute window per agent, counted in Redis (`INCR`, so concurrent calls are counted
exactly). Redis forgets a window by itself. If Redis does not answer the call is refused rather
than let through uncounted.
"""

import time
from collections.abc import Callable

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.sdlc.auth import StoreUnavailableError

WINDOW_SECONDS = 60
KEY_PREFIX = "sdlc:rate:"


class RateLimitedError(Exception):
    """The agent has used its calls for this minute.

    Attributes:
        retry_after: Seconds until the next window opens.
    """

    def __init__(self, retry_after: int) -> None:
        super().__init__(f"rate limited for {retry_after} s")
        self.retry_after = retry_after


class AgentRateLimiter:
    """Counts calls per agent per minute.

    Args:
        redis: The Redis the counts live in.
        per_minute: The calls one agent may make in a window.
        clock: The time in Unix seconds; tests replace it.
    """

    def __init__(
        self, redis: Redis, per_minute: int, clock: Callable[[], float] = time.time
    ) -> None:
        self._redis = redis
        self._per_minute = per_minute
        self._clock = clock

    async def take(self, agent: str) -> None:
        """Count one call for `agent`.

        Raises:
            RateLimitedError: If the agent is over its limit for this window.
            StoreUnavailableError: If Redis did not answer.
        """
        now = self._clock()
        window = int(now // WINDOW_SECONDS)
        key = f"{KEY_PREFIX}{agent}:{window}"
        try:
            async with self._redis.pipeline(transaction=True) as pipe:
                pipe.incr(key)
                # twice the window, so a clock a little off never leaves a count behind for ever
                pipe.expire(key, WINDOW_SECONDS * 2)
                used = int((await pipe.execute())[0])
        except (RedisError, OSError, TimeoutError) as exc:
            raise StoreUnavailableError(type(exc).__name__) from exc
        if used > self._per_minute:
            raise RateLimitedError(max(int((window + 1) * WINDOW_SECONDS - now), 1))
