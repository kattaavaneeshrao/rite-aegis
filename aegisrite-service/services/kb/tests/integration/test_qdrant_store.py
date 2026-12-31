"""Qdrant-specific behaviour beyond the shared contract: layout, alias mechanics, dimension checks."""

from __future__ import annotations

import asyncio
import uuid

import pytest
from qdrant_client import AsyncQdrantClient

from aegis_kb.embedding import FakeEmbedder
from aegis_kb.errors import DependencyUnavailable
from aegis_kb.ingest.reindex import build_generation
from aegis_kb.vectorstore import SearchFilter
from aegis_kb.vectorstore.qdrant import DENSE, SPARSE, QdrantStore, physical_name, slug, to_qdrant_filter
from tests.conftest import qdrant_store_ctx
from tests.factories import PRODUCT_A, make_embedded

pytestmark = pytest.mark.integration


def test_physical_names_are_deterministic_and_safe() -> None:
    assert slug("BAAI/bge-m3") == "baai-bge-m3" and slug("  Qwen3 Embedding 0.6B ") == "qwen3-embedding-0-6b"
    assert physical_name("kb_chunks", "BAAI/bge-m3", 2) == "kb_chunks__baai-bge-m3_v2"


def test_filter_translation_always_includes_the_security_conditions() -> None:
    f = to_qdrant_filter(
        SearchFilter(product_ids=frozenset({PRODUCT_A}), groups=frozenset({"ops"}), max_sensitivity=2)
    )
    keys = {c.key for c in f.must}  # type: ignore[union-attr]
    assert {"product_id", "acl_groups", "sensitivity"} <= keys


async def test_collection_layout(qdrant_url: str) -> None:
    async with qdrant_store_ctx(qdrant_url) as store:
        client: AsyncQdrantClient = store._c  # type: ignore[attr-defined]
        info = await client.get_collection(store.generation)
        vectors = info.config.params.vectors
        assert isinstance(vectors, dict) and vectors[DENSE].size == 64
        assert vectors[DENSE].datatype.value == "float16" and vectors[DENSE].distance.value == "Cosine"
        assert vectors[DENSE].hnsw_config.m == 16
        assert (
            info.config.params.sparse_vectors is not None
            and info.config.params.sparse_vectors[SPARSE].modifier.value == "idf"
        )
        schema = info.payload_schema
        assert (
            schema["product_id"].params.is_tenant is True
        )  # tenant index: filters apply inside the HNSW traversal
        for field in (
            "acl_groups",
            "document_id",
            "doc_type",
            "extra.rule_id",
            "extra.log_template_id",
            "sensitivity",
            "updated_at",
        ):
            assert field in schema, field


async def test_restart_reuses_the_existing_collection_and_checks_the_dimension(qdrant_url: str) -> None:
    async with qdrant_store_ctx(qdrant_url) as store:
        await store.upsert([make_embedded("persisted text", ref="p")])
        again = QdrantStore.from_url(
            qdrant_url,
            api_key=None,
            timeout_s=30,
            alias=store._alias,
            model="fake-bow",
            version=1,
            dim=64,
            hnsw_m=16,
            hnsw_ef_construct=64,  # type: ignore[attr-defined]
        )
        await again.ensure_ready()  # a second process starting up
        assert await again.count() == 1
        wrong = QdrantStore.from_url(
            qdrant_url,
            api_key=None,
            timeout_s=30,
            alias=store._alias,
            model="other",
            version=1,
            dim=1024,
            hnsw_m=16,
            hnsw_ef_construct=64,  # type: ignore[attr-defined]
        )
        with pytest.raises(DependencyUnavailable, match="64-dim vectors"):
            await wrong.ensure_ready()  # a model change must go through a reindex, never silently
        await again.aclose()
        await wrong.aclose()


async def test_unreachable_server_is_a_dependency_error() -> None:
    s = QdrantStore.from_url(
        "http://127.0.0.1:1",
        api_key=None,
        timeout_s=1,
        alias="x",
        model="m",
        version=1,
        dim=8,
        hnsw_m=16,
        hnsw_ef_construct=64,
    )
    assert await s.health() is False
    with pytest.raises(DependencyUnavailable):
        await s.ensure_ready()
    with pytest.raises(DependencyUnavailable):
        await s.count()
    await s.aclose()


async def test_reindex_to_a_different_dimension_with_an_atomic_alias_switch(qdrant_url: str) -> None:
    async with qdrant_store_ctx(qdrant_url) as store:
        emb = FakeEmbedder(dim=64)
        for i in range(5):
            await store.upsert([make_embedded(f"fusion table retry number {i}", ref=f"r{i}", embedder=emb)])
        old = store.generation
        new_embedder = FakeEmbedder(dim=96, model="fake-bow-96", version=2)
        result = await build_generation(store, new_embedder, name=f"{old}-v2", batch=2)
        assert result.points == 5

        client: AsyncQdrantClient = store._c  # type: ignore[attr-defined]
        assert (await client.get_collection(result.name)).config.params.vectors[DENSE].size == 96  # type: ignore[index]
        alias = store._alias  # type: ignore[attr-defined]
        aliases = {a.alias_name: a.collection_name for a in (await client.get_aliases()).aliases}
        assert aliases[alias] == old  # not switched yet

        flt = SearchFilter(product_ids=frozenset({PRODUCT_A}), groups=frozenset({"ops"}), max_sensitivity=2)
        pinned = await result.generation.search_dense(
            new_embedder._vec("fusion table retry number 3"), flt, 3, 64
        )  # type: ignore[attr-defined]
        assert (
            pinned[0].payload["embed_model"] == "fake-bow-96"
        )  # the new generation answers before activation

        await store.activate_generation(result.generation)
        aliases = {a.alias_name: a.collection_name for a in (await client.get_aliases()).aliases}
        assert aliases[alias] == result.name and store.generation == result.name
        assert await store.count() == 5
        top = await store.search_dense(new_embedder._vec("fusion table retry number 3"), flt, 1, 64)  # type: ignore[attr-defined]
        assert top[0].payload["external_ref"] == "r3"
        await store.drop_generation(old)
        assert old not in {c.name for c in (await client.get_collections()).collections}


async def test_concurrent_writers_to_one_document_converge(qdrant_url: str) -> None:
    import asyncio

    async with qdrant_store_ctx(qdrant_url) as store:
        ref = f"doc-{uuid.uuid4().hex[:6]}"
        await asyncio.gather(
            *(store.upsert([make_embedded(f"version {i} text", ref=ref, version=f"v{i}")]) for i in range(8))
        )
        assert await store.count() == 1  # deterministic ids: all writers hit the same point


async def test_two_services_starting_at_once_both_get_a_ready_store(qdrant_url: str) -> None:
    """The API and the worker call ensure_ready together on a new install: neither may fail on the other's work."""
    alias = f"t_{uuid.uuid4().hex[:10]}"

    def build() -> QdrantStore:
        return QdrantStore.from_url(
            qdrant_url,
            api_key=None,
            timeout_s=30,
            alias=alias,
            model="fake-bow",
            version=1,
            dim=64,
            hnsw_m=16,
            hnsw_ef_construct=64,
        )

    first, second, third = build(), build(), build()
    client = AsyncQdrantClient(url=qdrant_url)
    try:
        await asyncio.gather(first.ensure_ready(), second.ensure_ready(), third.ensure_ready())
        assert first.generation == second.generation == third.generation
        assert (await client.get_collection(alias)).config.params.vectors is not None
    finally:
        for col in (await client.get_collections()).collections:
            if col.name.startswith(alias):
                await client.delete_collection(col.name)
        await client.close()
