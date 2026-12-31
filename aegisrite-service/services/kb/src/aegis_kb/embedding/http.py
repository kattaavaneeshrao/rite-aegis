"""HTTP plumbing shared by every network embedder and reranker.

One place for the behaviour TRD 13.3 asks of a model client, so a new provider only describes its request and
response shapes:

* transient failures (timeouts, connection errors, 408, 424, 429, 5xx) retry with exponential backoff and jitter;
* a 413 is handed back to the caller, which splits the batch;
* any other 4xx is a request we built wrongly: it raises at once and never trips the circuit breaker;
* a circuit breaker (5 failures in 60 s opens for 30 s) turns a dead model server into an immediate error;
* the current trace id travels in a ``traceparent`` header.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from random import SystemRandom
from typing import Any

import httpx

from aegis_kb.embedding.base import CircuitBreaker, EmbeddingError, RerankError
from aegis_kb.observability import outbound_headers

log = logging.getLogger(__name__)

RETRYABLE = {408, 424, 429, 500, 502, 503, 504}
MAX_RETRY_AFTER_S = 10.0  # never make a caller wait longer than this because a server asked
Sleep = Callable[[float], Awaitable[None]]
_JITTER = SystemRandom()  # spreads retries out, so callers do not all come back at once


def retry_after(resp: httpx.Response) -> float | None:
    """The delay a 429 asked for in seconds (``Retry-After``), bounded; None when it did not ask or asked oddly."""
    raw = resp.headers.get("retry-after")
    if raw is None:
        return None
    try:
        seconds = float(raw)
    except ValueError:  # an HTTP date: not worth parsing here, use the ordinary backoff
        return None
    return min(MAX_RETRY_AFTER_S, max(0.0, seconds)) if seconds == seconds else None  # NaN guard


class ModelHttp:
    def __init__(
        self,
        base_url: str,
        *,
        timeout_s: float,
        breaker: CircuitBreaker,
        error_cls: type[EmbeddingError] | type[RerankError],
        client: httpx.AsyncClient | None = None,
        retries: int = 3,
        sleep: Sleep = asyncio.sleep,
        headers: dict[str, str] | None = None,
        secrets: tuple[str, ...] = (),
    ) -> None:
        self._client = client or httpx.AsyncClient(
            base_url=base_url.rstrip("/"), timeout=timeout_s, headers=headers or {}
        )
        self._owns_client = client is None
        self._breaker = breaker
        self._error = error_cls
        self._retries = retries
        self._sleep = sleep
        # credentials this client sends: a server that echoes one in an error body must not get it into our logs
        self._secrets = tuple(s for s in secrets if s)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    @property
    def breaker(self) -> CircuitBreaker:
        return self._breaker

    async def post(
        self, path: str, payload: dict[str, Any], headers: dict[str, str] | None = None
    ) -> httpx.Response:
        if not self._breaker.allow():
            raise self._error("model server circuit is open")
        try:
            return await self._send(path, payload, headers)
        except BaseException:
            # If this call was the half-open probe and ended without a verdict (cancelled by a timeout above us, a
            # client error, an unexpected exception), the breaker must not wait for it for ever.
            self._breaker.release()
            raise

    async def _send(
        self, path: str, payload: dict[str, Any], headers: dict[str, str] | None
    ) -> httpx.Response:
        last: str = ""
        headers = {**outbound_headers(), **(headers or {})}  # one trace from the browser to the model
        for attempt in range(self._retries + 1):
            delay: float | None = None
            try:
                resp = await self._client.post(path, json=payload, headers=headers)
            except httpx.HTTPError as exc:
                last = f"{type(exc).__name__}"
                self._breaker.failure()
            else:
                if resp.status_code < 400 or resp.status_code == 413:
                    self._breaker.success()
                    return resp
                last = f"HTTP {resp.status_code}"
                if resp.status_code == 429:
                    # Rate limited: the server is alive and asking us to slow down, which says nothing against it. Wait
                    # as long as it asks (bounded) without counting a failure, or two throttled calls would open the
                    # circuit for everyone, queries included.
                    delay = retry_after(resp)
                elif resp.status_code not in RETRYABLE:
                    # the server answered: a request we built wrongly says nothing against it, so it neither trips
                    # the breaker nor leaves a half-open probe unanswered
                    self._breaker.success()
                    raise self._error(
                        f"model server rejected the request ({last}): {self.scrub(resp.text)[:200]}"
                    )
                else:
                    self._breaker.failure()
            if attempt == self._retries or not self._breaker.allow():
                break
            await self._sleep(
                delay if delay is not None else min(8.0, 0.25 * 2**attempt) * (0.5 + _JITTER.random() / 2)
            )
        raise self._error(f"model server failed after retries ({last})")

    def scrub(self, text: str) -> str:
        """``text`` with every credential this client sends replaced by ``***``."""
        for secret in self._secrets:
            text = text.replace(secret, "***")
        return text

    async def get_json(self, path: str, headers: dict[str, str] | None = None) -> Any:
        try:
            resp = await self._client.get(path, headers=headers)
            resp.raise_for_status()
            return resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise self._error(f"{path}: {type(exc).__name__}") from exc
