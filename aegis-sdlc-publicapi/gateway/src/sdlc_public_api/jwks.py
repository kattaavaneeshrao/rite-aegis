"""Fetch a remote service's public key set and keep it for a few minutes, per URL.

A token whose key id is not in the cached set is the sign of a key rotation: the set is fetched again at once (at most
every `refetch_seconds`, so unknown key ids cannot make the gateway hammer the caller). When the caller's key set cannot
be fetched, the last one is used for up to `stale_seconds` past its time, so a short outage of the caller's key URL does
not refuse every request.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

logger = logging.getLogger(__name__)


class JwksUnavailableError(Exception):
    """The key set could not be fetched or is not a key set. Callers treat the request as unverifiable."""


@dataclass
class _Entry:
    fetched_at: float
    jwks: dict[str, Any]


def _has_kid(jwks: dict[str, Any], kid: object) -> bool:
    keys = jwks.get("keys")
    return isinstance(keys, list) and any(isinstance(k, dict) and k.get("kid") == kid for k in keys)


class JwksCache:
    """Per-URL cache of JWKS documents.

    Args:
        http: Client used for the fetches; the caller owns its lifecycle.
        ttl_seconds: How long a fetched key set is reused.
        refetch_seconds: The shortest gap between two fetches made for an unknown key id.
        stale_seconds: How long past its time a key set is still used when it cannot be fetched again.
        clock: Monotonic seconds; tests pass their own.
    """

    def __init__(
        self,
        http: httpx.AsyncClient,
        ttl_seconds: int = 300,
        *,
        refetch_seconds: int = 30,
        stale_seconds: int = 3600,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._http = http
        self._ttl = ttl_seconds
        self._refetch = refetch_seconds
        self._stale = stale_seconds
        self._clock = clock
        self._entries: dict[str, _Entry] = {}

    async def get(self, url: str, kid: object = None) -> dict[str, Any]:
        """Return the key set at `url`, from cache while it is fresh and knows `kid` (when one is given).

        Raises:
            JwksUnavailableError: On a network error, a non-200 response, or a body that is not a JWKS, with no key
                set young enough to fall back on.
        """
        now = self._clock()
        cached = self._entries.get(url)
        if cached is not None:
            age = now - cached.fetched_at
            fresh = age < self._ttl
            if fresh and (kid is None or _has_kid(cached.jwks, kid)):
                return cached.jwks
            if fresh and age < self._refetch:
                # an unknown key id again so soon: answer from the cache (the token fails as `unknown_kid`)
                return cached.jwks
        try:
            jwks = await self._fetch(url)
        except JwksUnavailableError:
            if cached is not None and now - cached.fetched_at < self._ttl + self._stale:
                logger.warning("caller key set unavailable; using the last one", extra={"context": {"url": url}})
                return cached.jwks
            raise
        self._entries[url] = _Entry(now, jwks)
        return jwks

    async def _fetch(self, url: str) -> dict[str, Any]:
        try:
            response = await self._http.get(url)
        except httpx.HTTPError as exc:
            raise JwksUnavailableError(f"could not fetch {url}: {type(exc).__name__}") from exc
        if response.status_code != 200:
            raise JwksUnavailableError(f"could not fetch {url}: HTTP {response.status_code}")
        try:
            document: Any = response.json()
        except ValueError as exc:
            raise JwksUnavailableError(f"{url} did not return JSON") from exc
        if not isinstance(document, dict) or not isinstance(document.get("keys"), list):
            raise JwksUnavailableError(f"{url} is not a JWKS (no `keys` list)")
        return {str(name): value for name, value in document.items()}
