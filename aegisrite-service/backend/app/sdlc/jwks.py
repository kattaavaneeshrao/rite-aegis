"""The SDLC service's public key set: fetched from its `/.well-known/jwks.json`, kept for a while.

The URL is a setting (`SDLC_INBOUND_JWKS_URL`), never something a request names. Only `https` is
fetched in production; plain `http` is allowed elsewhere (the local stack's service is on the
Docker network). Redirects are not followed and the answer is read only up to a small limit, so a
misbehaving endpoint cannot hold the request or fill memory.

A token with a key id not in the cached set makes one fresh fetch, so a rotated key is picked up
without waiting for the cache to age; fresh fetches are spaced out, so a stream of tokens with
made-up key ids cannot make Aegis hammer the service.
"""

import asyncio
import json
import time
from collections.abc import Callable
from typing import Any, Protocol
from urllib.parse import urlsplit

import httpx

FETCH_TIMEOUT_SECONDS = 5.0
MAX_JWKS_BYTES = 65_536
# The least time between two fetches forced by an unknown key id.
MIN_FORCED_REFRESH_SECONDS = 30.0


class JwksUnavailableError(Exception):
    """The key set could not be fetched, or is not a key set. The caller cannot decide: retry."""


class JwksSource(Protocol):
    """Where the service's keys come from; tests replace it."""

    async def get(self, *, refresh: bool = False) -> dict[str, Any]:
        """Return the key set. `refresh` asks for a fresh copy if one has not just been fetched."""
        ...


class HttpJwksSource:
    """Fetches the key set over HTTP and caches it.

    Args:
        url: The key set's address.
        production: True in production, where only `https` is fetched.
        ttl_seconds: How long a fetched set is reused.
        transport: An HTTP transport; tests give a mock one.
        clock: A monotonic clock in seconds; tests replace it.
    """

    def __init__(
        self,
        url: str,
        *,
        production: bool,
        ttl_seconds: float,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._url = url
        self._production = production
        self._ttl = ttl_seconds
        self._transport = transport
        self._clock = clock
        self._cached: dict[str, Any] | None = None
        self._fetched_at = 0.0
        self._lock = asyncio.Lock()

    async def get(self, *, refresh: bool = False) -> dict[str, Any]:
        """Return the key set from the cache while it is fresh.

        Raises:
            JwksUnavailableError: If the URL is not allowed here, or the fetch or parse fails.
        """
        async with self._lock:
            now = self._clock()
            age = now - self._fetched_at
            fresh = self._cached is not None and age < self._ttl
            forced = refresh and self._cached is not None and age >= MIN_FORCED_REFRESH_SECONDS
            if self._cached is not None and fresh and not forced:
                return self._cached
            self._cached = await self._fetch()
            self._fetched_at = self._clock()
            return self._cached

    async def _fetch(self) -> dict[str, Any]:
        scheme = urlsplit(self._url).scheme.lower()
        if scheme != "https" and not (scheme == "http" and not self._production):
            raise JwksUnavailableError(f"the key set URL must be https in production, not {scheme}")
        try:
            async with (
                httpx.AsyncClient(
                    timeout=FETCH_TIMEOUT_SECONDS,
                    follow_redirects=False,
                    transport=self._transport,
                ) as http,
                http.stream("GET", self._url) as response,
            ):
                response.raise_for_status()
                body = b""
                async for chunk in response.aiter_bytes():
                    body += chunk
                    if len(body) > MAX_JWKS_BYTES:
                        raise JwksUnavailableError("the key set is too large")
            document = json.loads(body)
        except (httpx.HTTPError, ValueError) as exc:
            raise JwksUnavailableError(
                f"could not fetch the key set: {type(exc).__name__}"
            ) from exc
        if not isinstance(document, dict) or not isinstance(document.get("keys"), list):
            raise JwksUnavailableError("the document is not a key set (no `keys` list)")
        return document
