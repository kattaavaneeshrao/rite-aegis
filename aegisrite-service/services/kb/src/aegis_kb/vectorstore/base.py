"""VectorStore: the one interface the pipeline and retriever talk to (TRD section 11).

Today it is implemented by Qdrant (and an in-memory reference for tests); the pgvector
implementation described in the TRD plugs in behind the same interface. Anything the rest of
the service needs from a store is on this protocol, nothing store-specific leaks out.

Security model: every read goes through a :class:`SearchFilter`, which cannot be built without
at least one product id and one ACL group; filters apply *before* ranking (TRD 10.4). There is
deliberately no unfiltered search method.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from aegis_kb.domain import Chunk, DocType, EmbeddedChunk
from aegis_kb.errors import PolicyDenied

# Payload keys under `extra` that are indexed for exact-match lookups (similar-incident matching).
INDEXED_EXTRA_KEYS = (
    "rule_id",
    "log_template_id",
    "component",
    "entity_id",
    "resolution_type",
    "catalog_kind",
)


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def generation_name(current: str, model: str, version: int) -> str:
    """Name for the generation an embedding-model change builds next: the active generation's prefix (the
    collection or table name) plus the model and version, so every store names generations the same way."""
    return f"{current.partition('__')[0] or current}__{slug(model)}_v{version}"


@dataclass(frozen=True)
class SearchFilter:
    product_ids: frozenset[uuid.UUID]
    groups: frozenset[str]
    max_sensitivity: int
    doc_types: frozenset[str] = frozenset()
    component_ids: frozenset[str] = frozenset()
    entity_ids: frozenset[str] = frozenset()
    updated_after: datetime | None = None
    extra_equals: tuple[tuple[str, str], ...] = ()  # (extra key, value): all must match
    extra_any: tuple[tuple[str, str], ...] = ()  # (extra key, value): at least one must match, if present

    def __post_init__(self) -> None:
        if not self.product_ids:
            raise PolicyDenied("a search must be scoped to at least one product")
        if not self.groups:
            raise PolicyDenied("a search must carry the caller's ACL groups")
        if self.max_sensitivity < 1:
            raise PolicyDenied("invalid sensitivity ceiling")
        for k, _ in (*self.extra_equals, *self.extra_any):
            if k not in INDEXED_EXTRA_KEYS:
                raise ValueError(f"extra key {k!r} is not indexed")


@dataclass
class Hit:
    chunk_id: uuid.UUID
    score: float
    payload: dict[str, Any]


@dataclass
class StoredPoint:
    chunk_id: uuid.UUID
    payload: dict[str, Any]


@dataclass
class StoreStats:
    points: int = 0
    generation: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


class VectorStore(Protocol):
    @property
    def generation(self) -> str:
        """Name of the physical collection/column set reads and writes currently use."""
        ...

    async def ensure_ready(self) -> None: ...

    async def upsert(self, chunks: list[EmbeddedChunk]) -> None:
        """Idempotent by chunk id: re-upserting a document overwrites its own points."""
        ...

    async def delete_stale(self, product_id: uuid.UUID, document_id: uuid.UUID, keep_version: str) -> None:
        """Remove every chunk of the document whose doc_version differs (supersede)."""
        ...

    async def delete_document(self, product_id: uuid.UUID, document_id: uuid.UUID) -> None: ...

    async def delete_product(self, product_id: uuid.UUID) -> None: ...

    async def set_acl(
        self, product_id: uuid.UUID, document_id: uuid.UUID, acl_groups: list[str], sensitivity: int
    ) -> None:
        """Change who may see a document without touching its vectors (no re-embedding)."""
        ...

    async def search_dense(
        self, vector: list[float], flt: SearchFilter, limit: int, ef: int
    ) -> list[Hit]: ...

    async def search_sparse(
        self, indices: list[int], values: list[float], flt: SearchFilter, limit: int
    ) -> list[Hit]: ...

    async def find(self, flt: SearchFilter, limit: int) -> list[Hit]:
        """Filter-only lookup (no ranking), newest first: candidates by exact keys."""
        ...

    async def count(self, product_id: uuid.UUID | None = None) -> int: ...

    async def health(self) -> bool: ...

    # --- generations: how an embedding-model change is rolled out (TRD 10.2) ---------------
    def scan(self, batch: int = 256) -> AsyncIterator[list[StoredPoint]]:
        """All points' payloads in the active generation, for re-embedding."""
        ...

    async def create_generation(self, name: str, dim: int | None = None) -> VectorStore:
        """A new, empty generation (own HNSW index, optionally a different vector size).

        The returned handle reads *and* writes that generation, so it can be filled and evaluated
        while the main store keeps serving the active one."""
        ...

    async def activate_generation(self, generation: VectorStore) -> None:
        """Atomically point reads at the new generation."""
        ...

    async def drop_generation(self, name: str) -> None: ...


def chunk_from_payload(p: dict[str, Any]) -> Chunk:
    """Inverse of build_payload (re-embedding reads chunks back from the store)."""
    return Chunk(
        chunk_id=uuid.UUID(p["chunk_id"]),
        product_id=uuid.UUID(p["product_id"]),
        source_id=uuid.UUID(p["source_id"]),
        document_id=uuid.UUID(p["document_id"]),
        ordinal=int(p["ordinal"]),
        doc_type=DocType(p["doc_type"]),
        content=p["content"],
        heading_path=p.get("heading_path") or "",
        token_count=int(p.get("token_count") or 0),
        component_ids=list(p.get("component_ids") or []),
        entity_ids=list(p.get("entity_ids") or []),
        acl_groups=list(p.get("acl_groups") or []),
        sensitivity=int(p.get("sensitivity", 1)),
        title=p.get("title"),
        url=p.get("url"),
        version=p.get("version"),
        external_ref=p.get("external_ref") or "",
        updated_at=datetime.fromisoformat(p["updated_at"]),
        extra=dict(p.get("extra") or {}),
    )


def build_payload(ec: EmbeddedChunk) -> dict[str, Any]:
    c = ec.chunk
    return {
        "chunk_id": str(c.chunk_id),
        "product_id": str(c.product_id),
        "source_id": str(c.source_id),
        "document_id": str(c.document_id),
        "ordinal": c.ordinal,
        "doc_type": c.doc_type.value,
        "content": c.content,
        "heading_path": c.heading_path,
        "token_count": c.token_count,
        "component_ids": list(c.component_ids),
        "entity_ids": list(c.entity_ids),
        "acl_groups": list(c.acl_groups),
        "sensitivity": int(c.sensitivity),
        "title": c.title,
        "url": c.url,
        "version": c.version,
        "external_ref": c.external_ref,
        "updated_at": c.updated_at.isoformat(),
        "embed_model": ec.embed_model,
        "embed_version": ec.embed_version,
        "redaction_version": ec.redaction_version,
        "doc_version": ec.document_version,
        "extra": dict(c.extra),
    }
