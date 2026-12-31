"""Composition root: builds every collaborator from Settings, in one place.

The API, the sync worker and the CLI all call :func:`build_services`, so they cannot drift apart
(e.g. an API that embeds with one model while the worker indexes with another).

Every swappable part (embedder, reranker, vector store, object store, metadata repository) is created through the
provider registry from the name in Settings, so supporting another vector database or model server is a new
provider, not a change here. See :mod:`aegis_kb.providers`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from aegis_kb import providers
from aegis_kb.audit import AuditSink, LogAuditSink
from aegis_kb.config import Settings
from aegis_kb.db.repo import MetadataRepo
from aegis_kb.embedding import (
    CachedEmbedder,
    Embedder,
    InMemoryEmbeddingCache,
    Reranker,
)
from aegis_kb.errors import ProviderError
from aegis_kb.ingest import IngestPipeline, SyncWorker
from aegis_kb.retrieval import (
    ProductVocabulary,
    QueryRewriter,
    Retriever,
    SimilarIncidentMatcher,
    load_vocabulary,
)
from aegis_kb.storage import MemoryObjectStore, ObjectStore
from aegis_kb.vectorstore import VectorStore


@dataclass
class Services:
    settings: Settings
    repo: MetadataRepo
    store: VectorStore
    embedder: Embedder
    reranker: Reranker | None
    objects: ObjectStore
    audit: AuditSink
    pipeline: IngestPipeline
    retriever: Retriever
    matcher: SimilarIncidentMatcher
    cache: Any = None  # the embedding cache (shared with a reindex so the next sync is cheap)
    _closers: list[Any] = field(default_factory=list)

    def worker(self, worker_id: str | None = None) -> SyncWorker:
        return SyncWorker(self.settings, self.repo, self.pipeline, worker_id=worker_id)

    async def aclose(self) -> None:
        for c in reversed(self._closers):
            try:
                await c()
            except Exception:  # noqa: S110 - shutting down: best effort
                pass


async def build_services(
    settings: Settings, *, audit: AuditSink | None = None, prepare: bool = True
) -> Services:
    """`prepare` creates the vector collection/alias and the object bucket if missing."""
    ctx = providers.BuildContext(prepare=prepare)
    try:
        return await _build(settings, audit, ctx)
    except BaseException:
        for close in reversed(ctx.closers):  # a half-built service must not leak connections
            try:
                await close()
            except Exception:  # noqa: S110 - best effort
                pass
        raise


async def _build(settings: Settings, audit: AuditSink | None, ctx: providers.BuildContext) -> Services:
    providers.load_plugins(settings.plugins)

    # --- metadata --------------------------------------------------------------------------------
    repo: MetadataRepo = await providers.build("metadata_repo", settings.metadata_backend, settings, ctx)
    cache: Any = ctx.shared.get("embedding_cache") or InMemoryEmbeddingCache()

    # --- models ----------------------------------------------------------------------------------
    inner: Embedder = await providers.build("embedder", settings.embed_backend, settings, ctx)
    if inner.dim == 0:  # EMBED_DIM=0: ask the model once and use its answer everywhere below
        await inner.embed_query("dimension probe")
        if inner.dim == 0:
            raise ProviderError(f"the {settings.embed_backend} embedder did not report its dimension")
    if settings.embed_dim != inner.dim:
        # an explicit EMBED_DIM that disagrees with the model is a configuration error, caught here and not as a
        # vector-size failure from the store on the first upsert
        if settings.embed_dim != 0:
            raise ProviderError(
                f"EMBED_DIM is {settings.embed_dim} but the {settings.embed_backend} embedder "
                f"({inner.model}) produces {inner.dim}-dimensional vectors"
            )
        settings = settings.model_copy(update={"embed_dim": inner.dim})
    embedder: Embedder = CachedEmbedder(inner, cache)

    reranker: Reranker | None = None
    if settings.rerank_enabled:
        reranker = await providers.build("reranker", settings.rerank_backend, settings, ctx)

    # --- stores ----------------------------------------------------------------------------------
    store: VectorStore = await providers.build("vector_store", settings.vector_backend, settings, ctx)

    objects: ObjectStore
    if (
        settings.object_backend == "local"
        and settings.vector_backend == "memory"
        and settings.env == "local"
        and settings.metadata_backend == "memory"
    ):
        objects = MemoryObjectStore()  # a fully in-memory local run keeps the raw files in memory too
    else:
        objects = await providers.build("object_store", settings.object_backend, settings, ctx)

    if ctx.prepare:
        await store.ensure_ready()

    sink = audit or LogAuditSink()
    vocab = load_vocabulary(settings.vocabulary_path) if settings.vocabulary_path else {}
    pipeline = IngestPipeline(
        settings, store=store, embedder=embedder, repo=repo, objects=objects, audit=sink
    )
    retriever = Retriever(
        settings,
        store=store,
        embedder=embedder,
        reranker=reranker,
        rewriter=QueryRewriter(vocab),
        vocabulary=ProductVocabulary(repo),
        audit=sink,
    )
    matcher = SimilarIncidentMatcher(settings, store=store, embedder=embedder)
    return Services(
        settings,
        repo,
        store,
        embedder,
        reranker,
        objects,
        sink,
        pipeline,
        retriever,
        matcher,
        cache,
        ctx.closers,
    )
