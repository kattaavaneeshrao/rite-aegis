"""HTTP clients for Hugging Face Text Embeddings Inference (TEI): /embed and /rerank.

The retry, circuit-breaker and batching behaviour (TRD 10.2, 13.3) lives in :mod:`aegis_kb.embedding.http` and
:mod:`aegis_kb.embedding.batching`, shared with every other provider; this module only knows TEI's request and
response shapes.
"""

from __future__ import annotations

import asyncio
import math

import httpx

from aegis_kb.embedding.base import CircuitBreaker, EmbeddingError, RerankError
from aegis_kb.embedding.batching import BatchingEmbedder
from aegis_kb.embedding.http import ModelHttp, Sleep
from aegis_kb.embedding.remote import auth_headers

_TeiHttp = ModelHttp  # the name this class had before it was shared


class TeiEmbedder(BatchingEmbedder):
    def __init__(
        self,
        base_url: str,
        *,
        model: str,
        version: int,
        dim: int,
        batch_size: int = 64,
        query_template: str = "{query}",
        timeout_s: float = 60.0,
        ingest_concurrency: int = 2,
        interactive_concurrency: int = 8,
        breaker: CircuitBreaker | None = None,
        client: httpx.AsyncClient | None = None,
        sleep: Sleep = asyncio.sleep,
        api_key: str | None = None,
    ) -> None:
        super().__init__(
            model=model,
            version=version,
            dim=dim,
            batch_size=batch_size,
            query_template=query_template,
            ingest_concurrency=ingest_concurrency,
            interactive_concurrency=interactive_concurrency,
        )
        self._http = ModelHttp(
            base_url,
            timeout_s=timeout_s,
            breaker=breaker or CircuitBreaker(),
            error_cls=EmbeddingError,
            client=client,
            sleep=sleep,
            secrets=(api_key,) if api_key else (),
        )
        # a bearer key, for TEI behind a gateway or a Hugging Face Inference Endpoint; per request so an injected client has it
        self._auth = auth_headers(api_key, {})

    @property
    def breaker(self) -> CircuitBreaker:
        return self._http.breaker

    async def aclose(self) -> None:
        await self._http.aclose()

    async def health(self) -> bool:
        try:
            await self._http.get_json("/info", self._auth)
        except EmbeddingError:
            return False
        return True

    async def _call(self, batch: list[str], *, is_query: bool = False) -> list[list[float]]:
        resp = await self._http.post(
            "/embed", {"inputs": batch, "normalize": True, "truncate": True}, self._auth
        )
        if resp.status_code == 413:
            if len(batch) == 1:
                raise EmbeddingError("single input rejected as too large")
            mid = len(batch) // 2
            return [
                *await self._call(batch[:mid], is_query=is_query),
                *await self._call(batch[mid:], is_query=is_query),
            ]
        try:
            vectors = resp.json()
        except ValueError as exc:
            raise EmbeddingError("model server returned invalid JSON") from exc
        return self._finish(vectors, len(batch))


class TeiReranker:
    def __init__(
        self,
        base_url: str,
        *,
        model: str,
        timeout_s: float = 15.0,
        max_text_chars: int = 6_000,
        batch_size: int = 32,
        breaker: CircuitBreaker | None = None,
        client: httpx.AsyncClient | None = None,
        sleep: Sleep = asyncio.sleep,
        api_key: str | None = None,
    ) -> None:
        self.model = model
        self._auth = auth_headers(api_key, {})
        self._max = max_text_chars
        self._batch = batch_size
        self._http = ModelHttp(
            base_url,
            timeout_s=timeout_s,
            breaker=breaker or CircuitBreaker(),
            error_cls=RerankError,
            client=client,
            # a timeout means the reranker is overloaded: retrying doubles the wait for the user, and
            # search already degrades gracefully without it
            retries=0,
            sleep=sleep,
            secrets=(api_key,) if api_key else (),
        )

    @property
    def breaker(self) -> CircuitBreaker:
        return self._http.breaker

    async def aclose(self) -> None:
        await self._http.aclose()

    async def health(self) -> bool:
        try:
            await self._http.get_json("/info", self._auth)
        except RerankError:
            return False
        return True

    async def rerank(self, query: str, texts: list[str]) -> list[float]:
        """Scores in input order. Large candidate lists are split into batches the server accepts
        (TEI refuses more than --max-client-batch-size texts per request, 32 by default)."""
        if not texts:
            return []
        scores: list[float] = []
        for i in range(0, len(texts), self._batch):
            scores.extend(await self._rerank_batch(query, texts[i : i + self._batch]))
        return scores

    async def _rerank_batch(self, query: str, texts: list[str]) -> list[float]:
        resp = await self._http.post(
            "/rerank",
            {"query": query, "texts": [t[: self._max] for t in texts], "raw_scores": False, "truncate": True},
            self._auth,
        )
        if resp.status_code == 413:
            raise RerankError("rerank request too large")
        return self._parse(resp, len(texts))

    @staticmethod
    def _parse(resp: httpx.Response, n: int) -> list[float]:
        """Scores in input order, each clamped to [0, 1] (the range the retriever's relevance bar assumes). A row whose
        index is not one of the ``n`` texts, a repeated index or a score that is not a finite number is an invalid
        response: an out-of-range index must never silently land on another text's score. A text the server left out
        scores 0."""
        invalid = RerankError("model server returned an invalid rerank response")
        try:
            rows = resp.json()
        except ValueError as exc:
            raise invalid from exc
        if not isinstance(rows, list):
            raise invalid
        scores = [0.0] * n
        seen: set[int] = set()
        for row in rows:
            if not isinstance(row, dict):
                raise invalid
            index, score = row.get("index"), row.get("score")
            if type(index) is not int or not 0 <= index < n or index in seen:
                raise invalid
            if isinstance(score, bool) or not isinstance(score, int | float) or not math.isfinite(score):
                raise invalid
            seen.add(index)
            scores[index] = min(1.0, max(0.0, float(score)))
        return scores
