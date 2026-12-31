from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

import pytest

from aegis_kb.audit import MemoryAuditSink
from aegis_kb.config import Settings
from aegis_kb.db.memory import MemoryMetadataRepo
from aegis_kb.domain import DocFormat, DocType, RawDocument, Source, SourceKind
from aegis_kb.embedding import FakeEmbedder
from aegis_kb.ingest import IngestPipeline
from aegis_kb.storage import MemoryObjectStore
from aegis_kb.vectorstore import MemoryVectorStore, SearchFilter


@dataclass
class Env:
    settings: Settings
    store: MemoryVectorStore
    repo: MemoryMetadataRepo
    objects: MemoryObjectStore
    audit: MemoryAuditSink
    embedder: FakeEmbedder
    pipeline: IngestPipeline
    source: Source
    product: uuid.UUID

    def raw(self, ref: str, text: str, *, fmt: DocFormat = DocFormat.MARKDOWN, **kw: Any) -> RawDocument:
        kw.setdefault("doc_type", DocType.RUNBOOK)
        return RawDocument(external_ref=ref, content=text.encode(), format=fmt, **kw)

    def flt(self, **kw: Any) -> SearchFilter:
        base: dict[str, Any] = {
            "product_ids": frozenset({self.product}),
            "groups": frozenset({"ops", "finance", "sre"}),
            "max_sensitivity": 3,
        }
        base.update(kw)
        return SearchFilter(**base)

    async def all_payloads(self) -> list[dict[str, Any]]:
        return [h.payload for h in await self.store.find(self.flt(), 1000)]

    def rebuild(self, **settings: Any) -> IngestPipeline:
        return make_pipeline(self.store, self.repo, self.objects, self.audit, self.embedder, **settings)


def make_pipeline(
    store: Any, repo: Any, objects: Any, audit: Any, embedder: Any, **settings: Any
) -> IngestPipeline:
    s = Settings(embed_dim=64, **settings)
    return IngestPipeline(s, store=store, embedder=embedder, repo=repo, objects=objects, audit=audit)


@pytest.fixture
def env() -> Env:
    product = uuid.uuid4()
    store, repo, objects, audit, embedder = (
        MemoryVectorStore(),
        MemoryMetadataRepo(),
        MemoryObjectStore(),
        MemoryAuditSink(),
        FakeEmbedder(dim=64),
    )
    source = Source(
        product_id=product, name="runbooks", kind=SourceKind.FILESYSTEM, default_acl_groups=["ops"]
    )
    return Env(
        settings=Settings(embed_dim=64),
        store=store,
        repo=repo,
        objects=objects,
        audit=audit,
        embedder=embedder,
        pipeline=make_pipeline(store, repo, objects, audit, embedder),
        source=source,
        product=product,
    )
