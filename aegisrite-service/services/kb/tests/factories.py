"""Builders shared by the unit, contract and integration tests."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from aegis_kb import ids
from aegis_kb.domain import Chunk, DocType, EmbeddedChunk
from aegis_kb.embedding import FakeEmbedder, encode_document

DIM = 64
EMBEDDER = FakeEmbedder(dim=DIM)

PRODUCT_A = uuid.UUID("00000000-0000-7000-8000-00000000000a")
PRODUCT_B = uuid.UUID("00000000-0000-7000-8000-00000000000b")
SOURCE_A = uuid.UUID("00000000-0000-7000-8000-0000000000a1")
SOURCE_B = uuid.UUID("00000000-0000-7000-8000-0000000000b1")


def make_embedded(
    text: str,
    *,
    product: uuid.UUID = PRODUCT_A,
    source: uuid.UUID | None = None,
    ref: str = "doc-1",
    ordinal: int = 0,
    groups: list[str] | None = None,
    sensitivity: int = 1,
    doc_type: DocType = DocType.RUNBOOK,
    components: list[str] | None = None,
    entities: list[str] | None = None,
    extra: dict[str, Any] | None = None,
    version: str = "v1",
    updated_at: datetime | None = None,
    heading_path: str = "",
    title: str | None = None,
    embedder: FakeEmbedder = EMBEDDER,
) -> EmbeddedChunk:
    src = source or (SOURCE_A if product == PRODUCT_A else uuid.uuid5(product, "source"))
    doc_id = ids.document_id(src, ref)
    chunk = Chunk(
        chunk_id=ids.chunk_id(doc_id, ordinal),
        product_id=product,
        source_id=src,
        document_id=doc_id,
        ordinal=ordinal,
        doc_type=doc_type,
        content=text,
        heading_path=heading_path,
        token_count=len(text.split()),
        component_ids=components or [],
        entity_ids=entities or [],
        acl_groups=groups if groups is not None else ["ops"],
        sensitivity=sensitivity,
        title=title or ref,
        url=f"https://docs.example/{ref}",
        version="1",
        external_ref=ref,
        updated_at=updated_at or datetime(2026, 10, 1, tzinfo=UTC),
        extra=extra or {},
    )
    idx, vals = encode_document(chunk.embed_text)
    return EmbeddedChunk(
        chunk=chunk,
        dense=embedder._vec(chunk.embed_text),
        sparse_indices=idx,
        sparse_values=vals,
        embed_model=embedder.model,
        embed_version=embedder.version,
        redaction_version="r1-test",
        document_version=version,
    )
