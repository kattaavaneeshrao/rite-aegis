"""BatchingEmbedder: the part of an embedder that does not depend on which model server it talks to.

A provider subclasses it and implements one method, :meth:`BatchingEmbedder._call`, which sends one batch and
returns the vectors. Everything else is shared, so every provider behaves the same under load (TRD 10.2, 13.3):

* batches of at most ``batch_size`` texts per request;
* ingestion is throttled below interactive retrieval: bulk calls wait while any interactive call is in flight,
  and run at a lower concurrency;
* the query template (``"Instruct: ...\\nQuery: {query}"`` for instruction-tuned models) is applied to queries;
* every vector is checked against the configured dimension and normalised to unit length.

``dim == 0`` means "unknown": the first response sets it, so ``AEGIS_KB_EMBED_DIM=0`` works with any model.
"""

from __future__ import annotations

import asyncio
import time
from abc import ABC, abstractmethod

from aegis_kb.embedding.base import EmbeddingError, Priority, l2_normalize


class BatchingEmbedder(ABC):
    def __init__(
        self,
        *,
        model: str,
        version: int,
        dim: int,
        batch_size: int = 64,
        query_template: str = "{query}",
        ingest_concurrency: int = 2,
        interactive_concurrency: int = 8,
    ) -> None:
        self.model = model
        self.version = version
        self.dim = dim
        self._batch = batch_size
        self._template = query_template
        self._ingest_sem = asyncio.Semaphore(ingest_concurrency)
        self._interactive_sem = asyncio.Semaphore(interactive_concurrency)
        self._interactive_inflight = 0
        self._idle = asyncio.Event()
        self._idle.set()
        self._health: tuple[float, bool] | None = None

    # --- what a provider supplies --------------------------------------------------------------------
    @abstractmethod
    async def _call(self, batch: list[str], *, is_query: bool = False) -> list[list[float]]:
        """Send one batch to the model and return its vectors, passed through :meth:`_finish`."""

    async def aclose(self) -> None:  # noqa: B027 - optional
        """Release connections. Providers with a client override this."""

    HEALTH_OK_FOR_S = 30.0  # how long a good answer is reused
    HEALTH_FAILED_FOR_S = 5.0  # and a bad one: recovery should show quickly

    async def health(self) -> bool:
        """True if the model answers. The default embeds one short text: a real, billed call for a hosted provider, and
        an orchestrator probes readiness every few seconds on every replica, so the answer is reused for a while."""
        now = time.monotonic()
        if self._health is not None:
            at, ok = self._health
            if now - at < (self.HEALTH_OK_FOR_S if ok else self.HEALTH_FAILED_FOR_S):
                return ok
        try:
            await self._call(["health check"], is_query=True)
            ok = True
        except EmbeddingError:
            ok = False
        self._health = (time.monotonic(), ok)
        return ok

    # --- shared --------------------------------------------------------------------------------------
    def _finish(self, vectors: object, expected: int) -> list[list[float]]:
        """Validate the count and dimension of a response and normalise each vector."""
        if not isinstance(vectors, list) or len(vectors) != expected:
            raise EmbeddingError(
                f"expected {expected} vectors, got {len(vectors) if isinstance(vectors, list) else 'none'}"
            )
        result: list[list[float]] = []
        for v in vectors:
            if not isinstance(v, list) or not v:
                raise EmbeddingError(f"expected a vector, got {type(v).__name__}")
            if self.dim == 0:
                self.dim = len(v)  # learned from the first response
            if len(v) != self.dim:
                raise EmbeddingError(f"expected {self.dim}-dim vectors, got {len(v)}")
            try:
                result.append(l2_normalize([float(x) for x in v]))
            except (TypeError, ValueError) as exc:
                raise EmbeddingError("vector holds a non-number") from exc
        return result

    async def embed(self, texts: list[str], *, priority: Priority = Priority.INGEST) -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(texts), self._batch):
            out.extend(await self._embed_batch(texts[i : i + self._batch], priority))
        return out

    async def embed_query(self, query: str) -> list[float]:
        prepared = self._template.format(query=query)
        return (await self._embed_batch([prepared], Priority.INTERACTIVE, is_query=True))[0]

    async def _embed_batch(
        self, batch: list[str], priority: Priority, *, is_query: bool = False
    ) -> list[list[float]]:
        if not batch:
            return []
        if priority is Priority.INTERACTIVE:
            async with self._interactive_sem:
                self._interactive_inflight += 1
                self._idle.clear()
                try:
                    return await self._call(batch, is_query=is_query)
                finally:
                    self._interactive_inflight -= 1
                    if self._interactive_inflight == 0:
                        self._idle.set()
        await self._idle.wait()  # background work yields to anyone waiting on a user's question
        async with self._ingest_sem:
            await self._idle.wait()
            return await self._call(batch, is_query=is_query)
