"""Whether Aegis's own knowledge base answers, for its box on the System Map (story M-06).

kb-api is Aegis's own service, at KB_BASE_URL from .env. Its `/healthz` is asked at most every
CACHE_SECONDS, with a short timeout, so reading a map never waits long on it.
"""

import time
from collections.abc import Callable
from dataclasses import dataclass

import httpx

from app.core.config import settings

CACHE_SECONDS = 30.0
TIMEOUT_SECONDS = 2.0


@dataclass(frozen=True)
class KbHealth:
    ok: bool
    detail: str


class KbHealthCheck:
    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._transport = transport
        self._clock = clock
        self._last: tuple[float, KbHealth] | None = None

    async def __call__(self) -> KbHealth:
        now = self._clock()
        if self._last is not None and now - self._last[0] < CACHE_SECONDS:
            return self._last[1]
        try:
            async with httpx.AsyncClient(
                base_url=settings.kb_base_url, timeout=TIMEOUT_SECONDS, transport=self._transport
            ) as client:
                answer = await client.get("/healthz")
            health = (
                KbHealth(True, "Answers its health check")
                if answer.status_code == 200
                else KbHealth(False, f"Its health check answered HTTP {answer.status_code}")
            )
        except httpx.HTTPError as exc:
            health = KbHealth(False, f"Not reachable ({type(exc).__name__})")
        self._last = (now, health)
        return health


kb_health = KbHealthCheck()
