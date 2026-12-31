"""Embedding and reranking contracts, plus the helpers every implementation shares."""

from __future__ import annotations

import math
import struct
import time
from collections.abc import Callable
from enum import StrEnum
from typing import Protocol

from aegis_kb.errors import DependencyUnavailable


class Priority(StrEnum):
    INTERACTIVE = "interactive"  # a user is waiting (Ask Aegis retrieval)
    INGEST = "ingest"  # background indexing; yields to interactive calls


class EmbeddingError(DependencyUnavailable):
    code = "embedding_unavailable"
    title = "Embedding service unavailable"


class RerankError(DependencyUnavailable):
    code = "reranker_unavailable"
    title = "Reranker unavailable"


class Embedder(Protocol):
    @property
    def model(self) -> str: ...

    @property
    def version(self) -> int: ...

    @property
    def dim(self) -> int:
        """Vector size. 0 only before a provider configured with ``EMBED_DIM=0`` has answered once."""
        ...

    async def embed(self, texts: list[str], *, priority: Priority = Priority.INGEST) -> list[list[float]]: ...

    async def embed_query(self, query: str) -> list[float]: ...


class Reranker(Protocol):
    model: str

    async def rerank(self, query: str, texts: list[str]) -> list[float]:
        """Relevance score (0..1, higher is better) for each text, in input order."""
        ...


class EmbeddingCache(Protocol):
    async def get_many(self, model: str, version: int, shas: list[str]) -> dict[str, list[float]]: ...

    async def put_many(self, model: str, version: int, items: dict[str, list[float]]) -> None: ...


def l2_normalize(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vec))
    if norm == 0.0 or not math.isfinite(norm):
        raise EmbeddingError("embedding has zero or non-finite norm")
    return [x / norm for x in vec]


def pack_f16(vec: list[float]) -> bytes:
    """Half-precision packing for the cache: 2 KB per 1,024-dim vector (matches halfvec storage)."""
    return struct.pack(f"<{len(vec)}e", *vec)


def unpack_f16(data: bytes) -> list[float]:
    return list(struct.unpack(f"<{len(data) // 2}e", data))


class CircuitBreaker:
    """5 failures within 60 s open the breaker for 30 s (TRD 13.3). Half-open lets one probe through."""

    def __init__(
        self,
        *,
        failures: int = 5,
        window_s: float = 60.0,
        open_s: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._failures = failures
        self._window = window_s
        self._open_for = open_s
        self._clock = clock
        self._events: list[float] = []
        self._opened_at: float | None = None
        self._probing = False
        self._probe_at = 0.0

    @property
    def state(self) -> str:
        if self._opened_at is None:
            return "closed"
        return "half_open" if self._clock() - self._opened_at >= self._open_for else "open"

    def allow(self) -> bool:
        s = self.state
        if s == "closed":
            return True
        # A probe that never reports back (its caller was cancelled, or ended in a way nobody told the breaker about)
        # must not keep the breaker half-open for ever: once it has been out as long as the breaker stays open,
        # another caller is let through.
        if s == "half_open" and (not self._probing or self._clock() - self._probe_at >= self._open_for):
            self._probing = True
            self._probe_at = self._clock()
            return True
        return False

    def release(self) -> None:
        """The caller that was let through as a half-open probe ended without a verdict: let the next one try."""
        self._probing = False

    def success(self) -> None:
        self._events.clear()
        self._opened_at = None
        self._probing = False

    def failure(self) -> None:
        now = self._clock()
        self._probing = False
        self._events = [t for t in self._events if now - t < self._window]
        self._events.append(now)
        if self._opened_at is not None or len(self._events) >= self._failures:
            self._opened_at = now
