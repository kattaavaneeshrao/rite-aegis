"""Deterministic stand-ins for the embedding and reranker models.

Used by the unit tests and by ``AEGIS_KB_EMBED_BACKEND=fake`` (local/dev only) so the whole
stack runs on a machine with no model server. The "embedding" is a hashed bag of stemmed terms,
so texts that share vocabulary are close: enough to exercise ranking, filtering and fusion
deterministically. It makes no claim about semantic quality; the real model does that.
"""

from __future__ import annotations

import math

from aegis_kb.embedding.base import EmbeddingError, Priority, RerankError, l2_normalize
from aegis_kb.embedding.sparse import term_index, tokenize


class FakeEmbedder:
    def __init__(self, dim: int = 64, *, model: str = "fake-bow", version: int = 1) -> None:
        self.model = model
        self.version = version
        self.dim = dim
        self.calls = 0
        self.texts_embedded = 0
        self.fail = False

    def _vec(self, text: str) -> list[float]:
        v = [0.0] * self.dim
        for term in tokenize(text):
            v[term_index(term) % self.dim] += 1.0
        if not any(v):
            v[0] = 1.0
        return l2_normalize(v)

    async def embed(self, texts: list[str], *, priority: Priority = Priority.INGEST) -> list[list[float]]:
        if self.fail:
            raise EmbeddingError("fake embedder is down")
        self.calls += 1
        self.texts_embedded += len(texts)
        return [self._vec(t) for t in texts]

    async def embed_query(self, query: str) -> list[float]:
        if self.fail:
            raise EmbeddingError("fake embedder is down")
        self.calls += 1
        return self._vec(query)


class FakeReranker:
    """Score = share of the query's terms found in the text, squashed to (0, 1)."""

    model = "fake-overlap"

    def __init__(self) -> None:
        self.fail = False
        self.calls = 0

    async def rerank(self, query: str, texts: list[str]) -> list[float]:
        if self.fail:
            raise RerankError("fake reranker is down")
        self.calls += 1
        q = set(tokenize(query))
        scores = []
        for t in texts:
            terms = set(tokenize(t))
            overlap = len(q & terms) / len(q) if q else 0.0
            scores.append(1 / (1 + math.exp(-8 * (overlap - 0.4))))
        return scores
