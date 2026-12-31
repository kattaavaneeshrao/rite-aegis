"""Fetch a client's public keys, and keep them for a few minutes.

A client's JWKS URL comes from our own `clients` table, not from a request. Even so the scheme
is limited: `https` everywhere, plain `http` only outside production, and `file://` only in the
test environment so tests need no server.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit
from urllib.request import url2pathname

import httpx

from aegis_sdlc.core.json_types import JsonValue

_FETCH_TIMEOUT_SECONDS = 5.0


class JwksUnavailableError(Exception):
    """The key set could not be fetched or is not a key set. Callers treat the request as unverifiable."""


class JwksClient(Protocol):
    """The two fields of a client row the cache needs."""

    @property
    def id(self) -> str: ...

    @property
    def jwks_url(self) -> str: ...


class JwksCache:
    """Per-URL cache of JWKS documents.

    Args:
        app_env: Deployment environment; decides which URL schemes are allowed.
        ttl_seconds: How long a fetched key set is reused.
        clock: Monotonic clock in seconds; tests replace it.
    """

    def __init__(
        self, *, app_env: str, ttl_seconds: int, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._app_env = app_env
        self._ttl = ttl_seconds
        self._clock = clock
        self._entries: dict[str, tuple[float, dict[str, JsonValue]]] = {}

    async def get(self, client: JwksClient) -> dict[str, JsonValue]:
        """Return the client's key set, from cache while it is fresh.

        Raises:
            JwksUnavailableError: If the URL scheme is not allowed here, or the fetch or parse fails.
        """
        url = client.jwks_url
        cached = self._entries.get(url)
        if cached is not None and self._clock() < cached[0]:
            return cached[1]
        jwks = await self._load(url)
        self._entries[url] = (self._clock() + self._ttl, jwks)
        return jwks

    async def _load(self, url: str) -> dict[str, JsonValue]:
        scheme = urlsplit(url).scheme.lower()
        production = self._app_env == "production"
        if scheme == "https" or (scheme == "http" and not production):
            document = await self._fetch(url)
        elif scheme == "file" and self._app_env == "test":
            document = await self._read(url)
        else:
            raise JwksUnavailableError(f"JWKS URL scheme {scheme!r} is not allowed in {self._app_env}")
        return _as_jwks(document)

    async def _fetch(self, url: str) -> object:
        try:
            async with httpx.AsyncClient(timeout=_FETCH_TIMEOUT_SECONDS, follow_redirects=False) as http:
                response = await http.get(url)
                response.raise_for_status()
                parsed: object = response.json()
                return parsed
        except (httpx.HTTPError, ValueError) as exc:
            raise JwksUnavailableError(f"could not fetch {url}: {type(exc).__name__}") from exc

    async def _read(self, url: str) -> object:
        # url2pathname: `file:///C:/keys/jwks.json` is `C:\keys\jwks.json` on Windows (`/C:/...` is no path there)
        path = Path(url2pathname(urlsplit(url).path))
        try:
            text = await asyncio.to_thread(path.read_text, encoding="utf-8")
            parsed: object = json.loads(text)
        except (OSError, ValueError) as exc:
            raise JwksUnavailableError(f"could not read {path}: {type(exc).__name__}") from exc
        return parsed


def _as_jwks(document: object) -> dict[str, JsonValue]:
    if not isinstance(document, dict) or not isinstance(document.get("keys"), list):
        raise JwksUnavailableError("document is not a JWKS (no `keys` list)")
    return {str(name): value for name, value in document.items()}
