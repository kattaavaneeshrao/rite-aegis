"""Content-hash embedding cache (TRD 13.3: "no recomputation on re-sync")."""

from __future__ import annotations

from aegis_kb.embedding.base import Embedder, EmbeddingCache, Priority
from aegis_kb.ids import sha256_hex


class InMemoryEmbeddingCache:
    def __init__(self) -> None:
        self._data: dict[tuple[str, int, str], list[float]] = {}

    async def get_many(self, model: str, version: int, shas: list[str]) -> dict[str, list[float]]:
        return {s: self._data[(model, version, s)] for s in shas if (model, version, s) in self._data}

    async def put_many(self, model: str, version: int, items: dict[str, list[float]]) -> None:
        for sha, vec in items.items():
            self._data[(model, version, sha)] = vec

    def __len__(self) -> int:
        return len(self._data)


class CachedEmbedder:
    """Wraps an Embedder; identical text embeds once per (model, version). Queries bypass the cache."""

    def __init__(self, inner: Embedder, cache: EmbeddingCache) -> None:
        self._inner = inner
        self._cache = cache
        self.inner = inner  # e.g. for health checks on the real client
        self.model = inner.model
        self.version = inner.version
        self.hits = 0
        self.misses = 0

    @property
    def dim(self) -> int:
        return self._inner.dim  # live: a provider run with dim 0 learns it from its first response

    async def embed(self, texts: list[str], *, priority: Priority = Priority.INGEST) -> list[list[float]]:
        if not texts:
            return []
        shas = [sha256_hex(t) for t in texts]
        found = await self._cache.get_many(self.model, self.version, list(dict.fromkeys(shas)))
        if self.dim:
            # entries written under another vector size (EMBED_OPTIONS dimensions or EMBED_DIM changed without a new
            # EMBED_VERSION) are misses, not answers: the store would refuse them later with a less helpful error
            found = {s: v for s, v in found.items() if len(v) == self.dim}
        missing = list(dict.fromkeys(s for s in shas if s not in found))
        if missing:
            by_sha = dict(zip(shas, texts, strict=True))
            vectors = await self._inner.embed([by_sha[s] for s in missing], priority=priority)
            fresh = dict(zip(missing, vectors, strict=True))
            await self._cache.put_many(self.model, self.version, fresh)
            found = {**found, **fresh}
        missing_set = set(missing)
        self.misses += sum(1 for s in shas if s in missing_set)
        self.hits += sum(1 for s in shas if s not in missing_set)
        return [found[s] for s in shas]

    async def embed_query(self, query: str) -> list[float]:
        return await self._inner.embed_query(query)
