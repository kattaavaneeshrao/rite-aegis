"""Factories for the providers that were built into the service from the start.

Each takes ``(settings, ctx)`` and returns the part, registering its cleanup with ``ctx.on_close``. They import
their heavy dependencies inside the function, so selecting ``memory`` never imports the Qdrant client and a
service that uses Qdrant never imports SQLAlchemy's PostgreSQL driver for the vector side.
"""

from __future__ import annotations

from typing import Any

from aegis_kb.config import Settings
from aegis_kb.errors import ProviderError
from aegis_kb.providers.registry import BuildContext

# --- embedders ---------------------------------------------------------------------------------------------


def tei_embedder(settings: Settings, ctx: BuildContext) -> Any:
    from aegis_kb.embedding import TeiEmbedder

    tei = TeiEmbedder(
        settings.embed_url,
        model=settings.embed_model,
        version=settings.embed_version,
        dim=settings.embed_dim,
        batch_size=settings.embed_batch_size,
        query_template=settings.embed_query_template,
        timeout_s=settings.embed_timeout_s,
        ingest_concurrency=settings.embed_ingest_concurrency,
        interactive_concurrency=settings.embed_interactive_concurrency,
        api_key=settings.embed_api_key.get_secret_value() if settings.embed_api_key else None,
    )
    ctx.on_close(tei.aclose)
    return tei


def fake_embedder(settings: Settings, ctx: BuildContext) -> Any:
    from aegis_kb.embedding import FakeEmbedder

    return FakeEmbedder(
        dim=settings.embed_dim or 64, model=settings.embed_model, version=settings.embed_version
    )


# --- rerankers ---------------------------------------------------------------------------------------------


def tei_reranker(settings: Settings, ctx: BuildContext) -> Any:
    from aegis_kb.embedding import TeiReranker

    tr = TeiReranker(
        settings.rerank_url,
        model=settings.rerank_model,
        timeout_s=settings.rerank_timeout_s,
        batch_size=settings.rerank_batch_size,
        api_key=settings.rerank_api_key.get_secret_value() if settings.rerank_api_key else None,
    )
    ctx.on_close(tr.aclose)
    return tr


def fake_reranker(settings: Settings, ctx: BuildContext) -> Any:
    from aegis_kb.embedding import FakeReranker

    return FakeReranker()


def no_reranker(settings: Settings, ctx: BuildContext) -> None:
    """``RERANK_BACKEND=none``: retrieval judges relevance by the dense similarity alone."""
    return None


# --- vector stores -----------------------------------------------------------------------------------------


def memory_vector_store(settings: Settings, ctx: BuildContext) -> Any:
    from aegis_kb.vectorstore import MemoryVectorStore

    return MemoryVectorStore()


def qdrant_vector_store(settings: Settings, ctx: BuildContext) -> Any:
    from aegis_kb.vectorstore.qdrant import QdrantStore

    qs = QdrantStore.from_url(
        settings.qdrant_url,
        api_key=settings.qdrant_api_key.get_secret_value() if settings.qdrant_api_key else None,
        timeout_s=settings.qdrant_timeout_s,
        alias=settings.qdrant_collection,
        model=settings.embed_model,
        version=settings.embed_version,
        dim=settings.embed_dim,
        hnsw_m=settings.hnsw_m,
        hnsw_ef_construct=settings.hnsw_ef_construct,
    )
    ctx.on_close(qs.aclose)
    return qs


# --- object stores -----------------------------------------------------------------------------------------


def local_object_store(settings: Settings, ctx: BuildContext) -> Any:
    from aegis_kb.storage import LocalObjectStore

    return LocalObjectStore(settings.object_local_root)


def memory_object_store(settings: Settings, ctx: BuildContext) -> Any:
    from aegis_kb.storage import MemoryObjectStore

    return MemoryObjectStore()


async def s3_object_store(settings: Settings, ctx: BuildContext) -> Any:
    from aegis_kb.storage import S3ObjectStore

    s3 = S3ObjectStore(
        bucket=settings.s3_bucket,
        endpoint_url=settings.s3_endpoint_url,
        access_key=settings.s3_access_key.get_secret_value() if settings.s3_access_key else None,
        secret_key=settings.s3_secret_key.get_secret_value() if settings.s3_secret_key else None,
        region=settings.s3_region,
    )
    if ctx.prepare:
        await s3.ensure_bucket()
    return s3


# --- metadata repositories ---------------------------------------------------------------------------------


def memory_metadata_repo(settings: Settings, ctx: BuildContext) -> Any:
    from aegis_kb.db.memory import MemoryMetadataRepo
    from aegis_kb.embedding import InMemoryEmbeddingCache

    ctx.shared["embedding_cache"] = InMemoryEmbeddingCache()
    return MemoryMetadataRepo()


def pg_metadata_repo(settings: Settings, ctx: BuildContext) -> Any:
    from aegis_kb.db.pg import PgEmbeddingCache, PgMetadataRepo, make_engine

    engine = make_engine(settings)
    ctx.shared["pg_engine"] = engine  # the pgvector store reuses this pool when it uses the same database
    ctx.shared["embedding_cache"] = PgEmbeddingCache(engine)
    ctx.on_close(engine.dispose)
    return PgMetadataRepo(engine, statement_timeout_ms=settings.db_statement_timeout_ms)


def require(settings: Settings, **needed: object) -> None:
    """Raise a ProviderError naming every setting in ``needed`` whose value is empty."""
    from aegis_kb.config import ENV_PREFIX

    missing = [f"{ENV_PREFIX}{name.upper()}" for name, value in needed.items() if not value]
    if missing:
        raise ProviderError(f"set {', '.join(missing)}")
