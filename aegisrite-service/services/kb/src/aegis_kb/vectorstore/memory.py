"""In-memory VectorStore: the executable reference for the store contract.

Brute-force cosine and BM25 over Python dicts. It exists for fast unit tests, for
``AEGIS_KB_VECTOR_BACKEND=memory`` on a laptop with no containers, and as the oracle the
shared contract suite compares every other backend against. Not for production data volumes.
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from aegis_kb.domain import EmbeddedChunk
from aegis_kb.embedding.sparse import bm25_idf
from aegis_kb.vectorstore.base import Hit, SearchFilter, StoredPoint, build_payload


@dataclass
class _Point:
    payload: dict[str, Any]
    dense: list[float]
    sparse: dict[int, float]


@dataclass
class _Registry:
    collections: dict[str, dict[uuid.UUID, _Point]] = field(default_factory=dict)
    active: str = ""


def matches(payload: dict[str, Any], flt: SearchFilter) -> bool:
    """The filter semantics every backend must implement identically."""
    if uuid.UUID(payload["product_id"]) not in flt.product_ids:
        return False
    if not flt.groups.intersection(payload.get("acl_groups") or ()):
        return False
    if int(payload.get("sensitivity", 99)) > flt.max_sensitivity:
        return False
    if flt.doc_types and payload.get("doc_type") not in flt.doc_types:
        return False
    if flt.component_ids and not flt.component_ids.intersection(payload.get("component_ids") or ()):
        return False
    if flt.entity_ids and not flt.entity_ids.intersection(payload.get("entity_ids") or ()):
        return False
    if flt.updated_after is not None and datetime.fromisoformat(payload["updated_at"]) < flt.updated_after:
        return False
    extra = payload.get("extra") or {}
    if any(extra.get(k) != v for k, v in flt.extra_equals):
        return False
    return not (flt.extra_any and not any(extra.get(k) == v for k, v in flt.extra_any))


class MemoryVectorStore:
    def __init__(
        self, *, generation: str = "gen1", registry: _Registry | None = None, pinned: bool = False
    ) -> None:
        self._reg = registry or _Registry()
        self._gen = generation
        self._pinned = pinned  # a generation handle reads its own collection even before it is activated
        self._reg.collections.setdefault(generation, {})
        if not self._reg.active:
            self._reg.active = generation

    # a store handle is bound to one generation for writes; reads follow the active generation
    @property
    def generation(self) -> str:
        return self._gen if self._pinned else self._reg.active

    @property
    def _write(self) -> dict[uuid.UUID, _Point]:
        return self._reg.collections[self._gen]

    @property
    def _read(self) -> dict[uuid.UUID, _Point]:
        return self._reg.collections[self._gen if self._pinned else self._reg.active]

    async def ensure_ready(self) -> None:
        return None

    async def upsert(self, chunks: list[EmbeddedChunk]) -> None:
        for ec in chunks:
            self._write[ec.chunk.chunk_id] = _Point(
                payload=build_payload(ec),
                dense=list(ec.dense),
                sparse=dict(zip(ec.sparse_indices, ec.sparse_values, strict=True)),
            )

    def _delete_where(self, pred: Any) -> None:
        col = self._write
        for cid in [cid for cid, p in col.items() if pred(p.payload)]:
            del col[cid]

    async def delete_stale(self, product_id: uuid.UUID, document_id: uuid.UUID, keep_version: str) -> None:
        self._delete_where(
            lambda p: (
                p["product_id"] == str(product_id)
                and p["document_id"] == str(document_id)
                and p["doc_version"] != keep_version
            )
        )

    async def delete_document(self, product_id: uuid.UUID, document_id: uuid.UUID) -> None:
        self._delete_where(
            lambda p: p["product_id"] == str(product_id) and p["document_id"] == str(document_id)
        )

    async def delete_product(self, product_id: uuid.UUID) -> None:
        self._delete_where(lambda p: p["product_id"] == str(product_id))

    async def set_acl(
        self, product_id: uuid.UUID, document_id: uuid.UUID, acl_groups: list[str], sensitivity: int
    ) -> None:
        for pt in self._write.values():
            p = pt.payload
            if p["product_id"] == str(product_id) and p["document_id"] == str(document_id):
                p["acl_groups"] = list(acl_groups)
                p["sensitivity"] = int(sensitivity)

    async def search_dense(self, vector: list[float], flt: SearchFilter, limit: int, ef: int) -> list[Hit]:
        scored = []
        for cid, pt in self._read.items():
            if matches(pt.payload, flt):
                scored.append(Hit(cid, sum(a * b for a, b in zip(vector, pt.dense, strict=True)), pt.payload))
        scored.sort(key=lambda h: (-h.score, str(h.chunk_id)))
        return scored[:limit]

    async def search_sparse(
        self, indices: list[int], values: list[float], flt: SearchFilter, limit: int
    ) -> list[Hit]:
        col = self._read
        n = len(col)
        df: Counter[int] = Counter()
        for pt in col.values():
            df.update(pt.sparse.keys())
        scored = []
        for cid, pt in col.items():
            if not matches(pt.payload, flt):
                continue
            s = sum(
                qv * pt.sparse[i] * bm25_idf(n, df[i])
                for i, qv in zip(indices, values, strict=True)
                if i in pt.sparse
            )
            if s > 0:
                scored.append(Hit(cid, s, pt.payload))
        scored.sort(key=lambda h: (-h.score, str(h.chunk_id)))
        return scored[:limit]

    async def find(self, flt: SearchFilter, limit: int) -> list[Hit]:
        hits = [Hit(cid, 0.0, pt.payload) for cid, pt in self._read.items() if matches(pt.payload, flt)]
        hits.sort(key=lambda h: (h.payload["updated_at"], str(h.chunk_id)), reverse=True)
        return hits[:limit]

    async def count(self, product_id: uuid.UUID | None = None) -> int:
        if product_id is None:
            return len(self._read)
        return sum(1 for p in self._read.values() if p.payload["product_id"] == str(product_id))

    async def health(self) -> bool:
        return True

    async def scan(self, batch: int = 256) -> AsyncIterator[list[StoredPoint]]:
        items = [StoredPoint(cid, dict(p.payload)) for cid, p in self._read.items()]
        for i in range(0, len(items), batch):
            yield items[i : i + batch]

    async def create_generation(self, name: str, dim: int | None = None) -> MemoryVectorStore:
        if name in self._reg.collections:
            raise ValueError(f"generation {name} already exists")
        return MemoryVectorStore(generation=name, registry=self._reg, pinned=True)

    async def activate_generation(self, generation: Any) -> None:
        self._reg.active = generation._gen
        self._gen = generation._gen  # this handle now writes to what it reads

    async def drop_generation(self, name: str) -> None:
        if name == self._reg.active:
            raise ValueError("cannot drop the active generation")
        self._reg.collections.pop(name, None)
