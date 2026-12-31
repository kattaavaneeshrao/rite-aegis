"""Elasticsearch and OpenSearch behaviour beyond the shared contract: layout, alias mechanics, dimension safety,
filtered kNN, score scale, bulk failures, concurrency, reindexing, credentials against a secured cluster.

Most tests run against both engines (the ``engine`` fixture); the request wiring that needs no server (headers,
TLS, retries, error mapping) is in ``tests/unit/test_search_engine_dsl.py``."""

from __future__ import annotations

import asyncio
import random
import uuid
from base64 import b64encode
from collections.abc import Iterator
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from aegis_kb import providers
from aegis_kb.config import Settings
from aegis_kb.domain import DocType
from aegis_kb.embedding import FakeEmbedder, encode_query
from aegis_kb.errors import DependencyUnavailable, ProviderError
from aegis_kb.ingest.reindex import build_generation
from aegis_kb.providers.registry import BuildContext
from aegis_kb.vectorstore import MemoryVectorStore, SearchFilter, VectorStore
from aegis_kb.vectorstore import search_engine_dsl as dsl
from aegis_kb.vectorstore.search_engine import ElasticsearchStore, OpenSearchStore, SearchEngineStore
from tests.conftest import (
    ELASTICSEARCH_IMAGE,
    NO_DISK_WATERMARK,
    _docker_ok,
    _search_engine_store_ctx,
    drop_search_engine_indexes,
    wait_for_search_engine,
)
from tests.factories import DIM, EMBEDDER, PRODUCT_A, PRODUCT_B, make_embedded

pytestmark = pytest.mark.integration


@dataclass(frozen=True)
class Engine:
    name: str
    url: str
    cls: type[SearchEngineStore]

    def ctx(
        self, dim: int = DIM, options: dict[str, Any] | None = None, **kw: Any
    ) -> AbstractAsyncContextManager[VectorStore]:
        return _search_engine_store_ctx(self.cls, self.url, dim, options or {}, **kw)


@pytest.fixture(params=["elasticsearch", "opensearch"])
def engine(request: pytest.FixtureRequest) -> Engine:
    cls = ElasticsearchStore if request.param == "elasticsearch" else OpenSearchStore
    return Engine(request.param, request.getfixturevalue(f"{request.param}_url"), cls)


def flt(**kw: Any) -> SearchFilter:
    base: dict[str, Any] = {
        "product_ids": frozenset({PRODUCT_A}),
        "groups": frozenset({"ops"}),
        "max_sensitivity": 2,
    }
    base.update(kw)
    return SearchFilter(**base)


def eng(store: VectorStore) -> SearchEngineStore:
    assert isinstance(store, SearchEngineStore)
    return store


async def api(store: VectorStore, method: str, path: str, **kw: Any) -> Any:
    """A raw request through the store's own client (for what the tests inspect behind the interface)."""
    reply = await eng(store)._client.request(method, path, **kw)
    return reply.json() if reply.content else {"status": reply.status_code}


def sibling(store: VectorStore, **kw: Any) -> SearchEngineStore:
    """Another process's view of the same alias: a second store with its own HTTP client."""
    s = eng(store)
    args: dict[str, Any] = {
        "index": s._alias,
        "model": "fake-bow",
        "version": 1,
        "dim": DIM,
        "hnsw_m": 16,
        "hnsw_ef_construct": 64,
    }
    return type(s).from_url(s._base, **{**args, **kw})


def _query(text_: str) -> tuple[list[int], list[float]]:
    return encode_query(text_)


# ------------------------------------------------------------------------ layout


async def test_index_layout(engine: Engine) -> None:
    async with engine.ctx() as store:
        s = eng(store)
        index = s.generation
        assert index == f"{s._alias}__fake-bow_v1"
        mapping = (await api(store, "GET", f"{index}/_mapping"))[index]["mappings"]
        assert mapping["dynamic"] == "strict"
        props = mapping["properties"]
        dense = props["dense"]
        if engine.name == "elasticsearch":
            assert (
                dense["type"] == "dense_vector" and dense["dims"] == DIM and dense["similarity"] == "cosine"
            )
            assert dense["index_options"]["type"] == "hnsw"
            assert dense["index_options"]["m"] == 16 and dense["index_options"]["ef_construction"] == 64
        else:
            assert dense["type"] == "knn_vector" and dense["dimension"] == DIM
            method = dense["method"]
            assert (
                method["name"] == "hnsw"
                and method["engine"] == "lucene"
                and method["space_type"] == "cosinesimil"
            )
            assert method["parameters"] == {"m": 16, "ef_construction": 64}
            settings = (await api(store, "GET", f"{index}/_settings"))[index]["settings"]["index"]
            assert settings["knn"] == "true"
        assert props["sparse"]["type"] == "rank_features"
        for name in (
            "chunk_id",
            "product_id",
            "document_id",
            "source_id",
            "doc_type",
            "acl_groups",
            "component_ids",
            "entity_ids",
        ):
            assert props[name]["type"] == "keyword", name
        assert props["sensitivity"]["type"] == "integer" and props["updated_at"]["type"] == "date_nanos"
        assert set(props["extra"]["properties"]) == set(dsl.INDEXED_EXTRA_KEYS)
        assert props["payload"]["enabled"] is False  # kept in _source, never indexed

        aliases = await api(store, "GET", f"_alias/{s._alias}")
        assert list(aliases) == [index]  # the alias names exactly one index


async def test_the_hnsw_and_shard_settings_come_from_the_configuration(engine: Engine) -> None:
    options = {"shards": 2, "replicas": 0}
    async with engine.ctx(options=options, hnsw_m=24, hnsw_ef_construct=100) as store:
        index = eng(store).generation
        dense = (await api(store, "GET", f"{index}/_mapping"))[index]["mappings"]["properties"]["dense"]
        if engine.name == "elasticsearch":
            assert dense["index_options"]["m"] == 24 and dense["index_options"]["ef_construction"] == 100
        else:
            assert dense["method"]["parameters"] == {"m": 24, "ef_construction": 100}
        settings = (await api(store, "GET", f"{index}/_settings"))[index]["settings"]["index"]
        assert settings["number_of_shards"] == "2" and settings["number_of_replicas"] == "0"
        await store.upsert([make_embedded(f"row {i}", ref=f"r{i}") for i in range(20)])
        assert len(await store.search_dense(EMBEDDER._vec("row"), flt(), 20, 100)) == 20  # across two shards


async def test_elasticsearch_can_quantise_vectors_to_int8(elasticsearch_url: str) -> None:
    async with _search_engine_store_ctx(
        ElasticsearchStore, elasticsearch_url, DIM, {"index_type": "int8_hnsw"}
    ) as store:
        index = eng(store).generation
        field = (await api(store, "GET", f"{index}/_mapping"))[index]["mappings"]["properties"]["dense"]
        assert field["index_options"]["type"] == "int8_hnsw"
        await store.upsert([make_embedded("quantised text", ref="q"), make_embedded("other words", ref="o")])
        top = await store.search_dense(EMBEDDER._vec("quantised text"), flt(), 2, 50)
        assert top[0].payload["external_ref"] == "q"


# ------------------------------------------------------------------------ restart and dimension


async def test_restart_reuses_the_index_and_checks_the_dimension(engine: Engine) -> None:
    async with engine.ctx() as store:
        await store.upsert([make_embedded("persisted text", ref="p")])
        again = sibling(store)
        await again.ensure_ready()  # a second process starting up
        assert await again.count() == 1 and again.generation == eng(store).generation
        wrong = sibling(store, model="other", dim=1024)
        with pytest.raises(
            DependencyUnavailable, match="64-dim vectors.*configured for 1024.*aegis-kb reindex"
        ):
            await wrong.ensure_ready()  # a model change must go through a reindex, never silently
        await again.aclose()
        await wrong.aclose()


async def test_a_vector_of_the_wrong_size_is_refused_with_the_reindex_hint(engine: Engine) -> None:
    async with engine.ctx() as store:
        other = FakeEmbedder(dim=96)
        with pytest.raises(ProviderError, match="aegis-kb reindex"):
            await store.upsert([make_embedded("wrong size", ref="bad", embedder=other)])
        with pytest.raises(ProviderError, match="aegis-kb reindex"):
            await store.search_dense(other._vec("wrong size"), flt(), 5, 50)
        assert await store.count() == 0


async def test_first_start_by_several_workers_at_once(engine: Engine) -> None:
    prefix = f"t_{uuid.uuid4().hex[:10]}"
    workers = [
        engine.cls.from_url(engine.url, index=prefix, model="fake-bow", version=1, dim=DIM) for _ in range(6)
    ]
    try:
        await asyncio.gather(*(w.ensure_ready() for w in workers))
        assert {w.generation for w in workers} == {f"{prefix}__fake-bow_v1"}
        assert list(await api(workers[0], "GET", f"_alias/{prefix}")) == [f"{prefix}__fake-bow_v1"]
        await workers[0].upsert([make_embedded("shared start", ref="s")])
        assert await workers[5].count() == 1
    finally:
        await drop_search_engine_indexes(workers[0]._client, prefix)
        for w in workers:
            await w.aclose()


async def test_an_index_that_has_the_alias_name_is_refused(engine: Engine) -> None:
    prefix = f"t_{uuid.uuid4().hex[:10]}"
    store = engine.cls.from_url(engine.url, index=prefix, model="fake-bow", version=1, dim=DIM)
    try:
        await store._client.put(prefix)  # a plain index where the alias should go
        with pytest.raises(ProviderError, match="is an index, not an alias"):
            await store.ensure_ready()
    finally:
        await store._client.delete(prefix)
        await store.aclose()


async def test_the_wrong_engine_is_named(engine: Engine) -> None:
    other = OpenSearchStore if engine.name == "elasticsearch" else ElasticsearchStore
    store = other.from_url(engine.url, index="t_wrong", model="m", version=1, dim=DIM)
    wanted = engine.name  # the backend that matches the server
    with pytest.raises(ProviderError, match=f"not {other.dialect_class.label}.*BACKEND={wanted}"):
        await store.ensure_ready()
    await store.aclose()


# ------------------------------------------------------------------------ generations and the alias


async def test_alias_switch_is_atomic_for_a_reader_that_keeps_working(engine: Engine) -> None:
    async with engine.ctx() as store:
        s = eng(store)
        old_refs = {f"old{i}" for i in range(6)}
        await store.upsert([make_embedded(f"completely old text {i}", ref=f"old{i}") for i in range(6)])
        old = store.generation
        new = await store.create_generation(f"{old}-next")
        assert new.generation == f"{old}-next" and new.generation != old
        await new.upsert([make_embedded("completely new generation text", ref="n")])
        assert await store.count() == 6 and await new.count() == 1  # readable before it is active
        assert list(await api(store, "GET", f"_alias/{s._alias}")) == [old]

        reader = sibling(store)  # another process serving traffic while the switch happens
        seen: list[set[str]] = []
        stop = asyncio.Event()

        async def read_loop() -> None:
            while not stop.is_set():
                hits = await reader.search_dense(EMBEDDER._vec("completely old text"), flt(), 10, 100)
                seen.append({h.payload["external_ref"] for h in hits})

        task = asyncio.create_task(read_loop())
        await asyncio.sleep(0.3)
        await store.activate_generation(new)
        await asyncio.sleep(0.5)
        stop.set()
        await task
        assert store.generation == new.generation
        assert list(await api(store, "GET", f"_alias/{s._alias}")) == [
            new.generation
        ]  # one index, the new one
        assert old_refs in seen and {"n"} in seen  # the reader saw both generations ...
        assert all(refs in (old_refs, {"n"}) for refs in seen)  # ... and never a mixture, an error or nothing
        assert await reader.count() == 1

        with pytest.raises(ValueError, match="active"):
            await store.drop_generation(store.generation)
        await store.drop_generation(old)
        assert (await api(store, "HEAD", old))["status"] == 404
        assert await store.count() == 1  # dropping the old one did not touch the active one
        await reader.aclose()


async def test_creating_an_existing_generation_is_refused(engine: Engine) -> None:
    async with engine.ctx() as store:
        await store.create_generation("again")
        with pytest.raises(ValueError, match="already exists"):
            await store.create_generation("again")
        with pytest.raises(ValueError, match="does not exist"):
            await store.activate_generation(
                type(store).from_url(eng(store)._base, index="t_x", model="m", version=1, dim=DIM)
            )


async def test_drop_generation_can_only_touch_our_indexes(engine: Engine) -> None:
    async with engine.ctx() as store:
        decoy = f"decoy-{uuid.uuid4().hex[:8]}"
        await eng(store)._client.put(decoy)
        try:
            await store.drop_generation(decoy)  # becomes <prefix>__<decoy>, which does not exist
            await store.drop_generation("*")  # a pattern is turned into a name, not expanded
            await store.drop_generation("_all")
            assert (await api(store, "HEAD", decoy))["status"] == 200
            assert (await api(store, "HEAD", store.generation))["status"] == 200
        finally:
            await eng(store)._client.delete(decoy)


async def test_reindex_to_a_different_dimension_with_an_atomic_alias_switch(engine: Engine) -> None:
    async with engine.ctx() as store:
        s = eng(store)
        emb = FakeEmbedder(dim=DIM)
        await store.upsert(
            [make_embedded(f"fusion table retry number {i}", ref=f"r{i}", embedder=emb) for i in range(5)]
        )
        old = store.generation
        new_embedder = FakeEmbedder(dim=96, model="fake-bow-96", version=2)
        result = await build_generation(store, new_embedder, name=f"{old}-v2", batch=2)
        assert result.points == 5

        new_index = result.generation.generation
        mapped = await api(store, "GET", f"{new_index}/_mapping")
        assert dsl.mapped_dim(mapped, new_index, s._dialect) == 96
        assert list(await api(store, "GET", f"_alias/{s._alias}")) == [old]  # not switched yet

        f = flt()
        pinned = await result.generation.search_dense(
            new_embedder._vec("fusion table retry number 3"), f, 3, 64
        )
        assert (
            pinned[0].payload["embed_model"] == "fake-bow-96"
        )  # the new generation answers before activation

        await store.activate_generation(result.generation)
        assert store.generation == new_index
        assert list(await api(store, "GET", f"_alias/{s._alias}")) == [new_index]
        assert await store.count() == 5
        top = await store.search_dense(new_embedder._vec("fusion table retry number 3"), f, 1, 64)
        assert top[0].payload["external_ref"] == "r3"
        await store.drop_generation(old)
        assert (await api(store, "HEAD", old))["status"] == 404
        # a restart with the new embedding size now passes the dimension check
        restarted = sibling(store, dim=96)
        await restarted.ensure_ready()
        assert restarted.generation == new_index
        await restarted.aclose()


# ------------------------------------------------------------------------ writes


async def test_set_acl_changes_visibility_without_touching_the_vectors(engine: Engine) -> None:
    async with engine.ctx() as store:
        c = make_embedded("rotate the staging purge schedule", ref="acl", groups=["ops"], sensitivity=1)
        await store.upsert([c])
        path = f"{store.generation}/_doc/{c.chunk.chunk_id}"
        before = (await api(store, "GET", path))["_source"]
        await store.set_acl(PRODUCT_A, c.chunk.document_id, ["finance", "sre"], 3)
        after = (await api(store, "GET", path))["_source"]
        assert after["dense"] == before["dense"] and after["sparse"] == before["sparse"]  # no re-embedding
        assert (after["acl_groups"], after["sensitivity"]) == (["finance", "sre"], 3)
        assert (after["payload"]["acl_groups"], after["payload"]["sensitivity"]) == (["finance", "sre"], 3)
        assert after["payload"]["content"] == c.chunk.content
        assert await store.find(flt(), 5) == []
        (hit,) = await store.find(flt(groups=frozenset({"sre"}), max_sensitivity=3), 5)
        assert hit.payload["acl_groups"] == ["finance", "sre"] and hit.payload["content"] == c.chunk.content
        # the keyword half and the dense half both follow the new ACL
        assert await store.search_sparse(*_query("rotate staging purge"), flt(), 5) == []
        assert (
            len(
                await store.search_sparse(
                    *_query("rotate staging purge"), flt(groups=frozenset({"sre"}), max_sensitivity=3), 5
                )
            )
            == 1
        )


async def test_acl_changes_do_not_touch_another_document_or_product(engine: Engine) -> None:
    async with engine.ctx() as store:
        a = make_embedded("same words here", ref="a", groups=["ops"])
        b = make_embedded("same words here", ref="b", groups=["ops"])
        other = make_embedded("same words here", product=PRODUCT_B, ref="a", groups=["ops"])
        await store.upsert([a, b, other])
        await store.set_acl(PRODUCT_A, a.chunk.document_id, ["finance"], 1)
        refs = {h.payload["external_ref"] for h in await store.find(flt(), 10)}
        assert refs == {"b"}
        assert {
            h.payload["external_ref"] for h in await store.find(flt(product_ids=frozenset({PRODUCT_B})), 10)
        } == {"a"}


async def test_a_bulk_partial_failure_raises_and_keeps_the_good_chunks(engine: Engine) -> None:
    async with engine.ctx() as store:
        good = make_embedded("fine text", ref="ok")
        bad = make_embedded("wrong size", ref="bad", embedder=FakeEmbedder(dim=96))
        with pytest.raises(
            ProviderError, match=rf"rejected 1 of 2 chunks: {bad.chunk.chunk_id}.*aegis-kb reindex"
        ):
            await store.upsert([good, bad])
        assert (
            await store.count() == 1
        )  # the request was a 200 and the good document was indexed: re-upsert is idempotent
        await store.upsert([good])
        assert await store.count() == 1


async def test_concurrent_upserts_of_overlapping_chunks_neither_fail_nor_mix(engine: Engine) -> None:
    async with engine.ctx() as store:
        rng = random.Random(7)

        def batch(worker: int) -> list[Any]:
            chunks = [
                make_embedded(
                    f"chunk {i} written by worker {worker}", ref="shared-doc", ordinal=i, version=f"v{worker}"
                )
                for i in range(30)
            ]
            rng.shuffle(chunks)  # every worker walks the same ids in a different order
            return chunks

        batches = [batch(w) for w in range(16)]
        await asyncio.gather(*(store.upsert(b) for b in batches))
        assert await store.count() == 30  # deterministic chunk ids: all writers hit the same 30 documents
        async for page in store.scan(100):
            for point in page:
                p = point.payload
                assert p["content"].endswith(
                    f"worker {p['doc_version'][1:]}"
                )  # no document mixes two writers
        doc = make_embedded("x", ref="shared-doc").chunk.document_id
        await store.delete_stale(PRODUCT_A, doc, "v-none")
        assert await store.count() == 0


async def test_deleting_a_document_that_is_being_rewritten_converges(engine: Engine) -> None:
    async with engine.ctx() as store:
        chunks = [make_embedded(f"part {i}", ref="busy", ordinal=i) for i in range(20)]
        await store.upsert(chunks)
        await asyncio.gather(
            store.upsert(chunks), store.delete_document(PRODUCT_A, chunks[0].chunk.document_id)
        )
        await store.delete_document(PRODUCT_A, chunks[0].chunk.document_id)
        assert await store.count() == 0


async def test_refresh_false_trades_read_after_write_for_speed(engine: Engine) -> None:
    async with engine.ctx(options={"refresh": "false"}) as store:
        await store.upsert([make_embedded(f"row {i}", ref=f"r{i}") for i in range(5)])
        await api(store, "POST", f"{store.generation}/_refresh")  # what the engine does itself every interval
        assert await store.count() == 5
        await store.delete_product(PRODUCT_A)  # by-query deletes are not refreshed either
        await api(store, "POST", f"{store.generation}/_refresh")
        assert await store.count() == 0
    async with engine.ctx(options={"refresh": "true"}) as store:
        await store.upsert([make_embedded("immediately visible", ref="v")])
        assert await store.count() == 1


# ------------------------------------------------------------------------ filters and ranking


async def test_a_selective_filter_among_many_products_still_returns_the_limit(engine: Engine) -> None:
    async with engine.ctx() as store:
        rng = random.Random(3)

        def unit(v: list[float]) -> list[float]:
            norm = sum(x * x for x in v) ** 0.5
            return [x / norm for x in v]

        query = unit([rng.gauss(0, 1) for _ in range(DIM)])
        near = lambda: unit([x + rng.gauss(0, 0.05) for x in query])  # noqa: E731
        far = lambda: unit([-x + rng.gauss(0, 0.05) for x in query])  # noqa: E731
        crowd = [
            make_embedded(f"other {i}", product=uuid.uuid5(PRODUCT_B, str(i % 40)), ref=f"o{i}").model_copy(
                update={"dense": near()}
            )
            for i in range(2000)
        ]
        mine = [
            make_embedded(f"target {i}", ref=f"t{i}").model_copy(update={"dense": far()}) for i in range(5)
        ]
        await store.upsert(crowd)
        await store.upsert(mine)

        # ef 40: all 40 nearest documents belong to other products, so only a pre-filter can find the five
        hits = await store.search_dense(query, flt(), 5, 40)
        assert {h.payload["external_ref"] for h in hits} == {f"t{i}" for i in range(5)}
        assert [h.score for h in hits] == sorted((h.score for h in hits), reverse=True)

        # the mechanism: the same filter applied *after* the graph search finds none of them
        s = eng(store)
        f = dsl.filter_query(flt())
        if engine.name == "elasticsearch":
            post: dict[str, Any] = {
                "size": 5,
                "knn": {"field": "dense", "query_vector": query, "k": 40, "num_candidates": 40},
                "post_filter": f,
            }
        else:
            post = {
                "size": 5,
                "query": {"bool": {"must": [{"knn": {"dense": {"vector": query, "k": 40}}}], "filter": [f]}},
            }
        found = (await api(store, "POST", f"{s._alias}/_search", json=post))["hits"]["hits"]
        assert len(found) < 5


async def test_limit_above_ef_still_returns_the_limit(engine: Engine) -> None:
    async with engine.ctx() as store:
        await store.upsert([make_embedded(f"row {i}", ref=f"r{i}") for i in range(60)])
        assert len(await store.search_dense(EMBEDDER._vec("row"), flt(), 50, 10)) == 50


async def test_dense_scores_are_cosine_similarities_like_the_other_stores(engine: Engine) -> None:
    async with engine.ctx() as store:
        mem = MemoryVectorStore()
        chunks = [
            make_embedded(t, ref=f"s{i}")
            for i, t in enumerate(
                ("kafka consumer lag grows", "staging disk is full", "ORA-12899 value too large")
            )
        ]
        query = EMBEDDER._vec("kafka lag")
        opposite = make_embedded("opposite direction", ref="neg").model_copy(
            update={"dense": [-x for x in query]}
        )
        chunks.append(opposite)
        await store.upsert(chunks)
        await mem.upsert(chunks)
        got = await store.search_dense(query, flt(), 4, 100)
        want = await mem.search_dense(query, flt(), 4, 100)
        assert [h.chunk_id for h in got] == [h.chunk_id for h in want]  # same order, higher is better
        for g, w in zip(got, want, strict=True):
            assert g.score == pytest.approx(w.score, abs=1e-3)  # the engine's (1 + cos) / 2, converted back
        assert got[-1].chunk_id == opposite.chunk.chunk_id and got[-1].score == pytest.approx(-1.0, abs=1e-3)
        assert all(-1.0 <= h.score <= 1.0 for h in got)
        self_match = await store.search_dense(chunks[0].dense, flt(), 1, 100)
        assert self_match[0].score == pytest.approx(1.0, abs=1e-3)


async def test_sparse_scores_are_inner_products_and_a_miss_returns_nothing(engine: Engine) -> None:
    async with engine.ctx() as store:
        ec = make_embedded("many terms", ref="big")
        rng = random.Random(1)
        indices = sorted(rng.sample(range(2**32), 1500))
        values = [1.0 + (i % 7) for i in range(1500)]
        await store.upsert([ec.model_copy(update={"sparse_indices": indices, "sparse_values": values})])
        heaviest = indices[values.index(7.0)]
        (hit,) = await store.search_sparse([heaviest], [1.0], flt(), 5)
        assert hit.payload["external_ref"] == "big"
        assert hit.score == pytest.approx(7.0, rel=0.02)  # rank_features keep about three significant digits
        (twice,) = await store.search_sparse([heaviest], [2.5], flt(), 5)
        assert twice.score == pytest.approx(17.5, rel=0.02)  # linear in the query weight
        both = await store.search_sparse([heaviest, indices[values.index(6.0)]], [1.0, 1.0], flt(), 5)
        assert both[0].score == pytest.approx(13.0, rel=0.02)  # the sum over the shared terms
        assert await store.search_sparse([2**32 - 5], [1.0], flt(), 5) == []  # a term the chunk does not have
        assert await store.search_sparse([], [], flt(), 5) == []


async def test_a_query_with_thousands_of_terms_keeps_its_heaviest_and_does_not_hit_the_clause_limit(
    engine: Engine,
) -> None:
    async with engine.ctx() as store:
        await store.upsert([make_embedded("the needle chunk", ref="needle")])
        needle = make_embedded("the needle chunk", ref="needle")
        target = needle.sparse_indices[0]
        junk = [10_000_000 + i for i in range(4000)]
        weights = [1.0] * len(junk)
        hits = await store.search_sparse(
            [*junk, target], [*weights, 50.0], flt(), 5
        )  # the heaviest term survives the cap
        assert [h.payload["external_ref"] for h in hits] == ["needle"]
        # and a query whose only matching term is lighter than 1,000 others loses it (documented)
        none = await store.search_sparse([*junk[:1500], target], [*[2.0] * 1500, 0.5], flt(), 5)
        assert none == []


async def test_filters_mean_exactly_what_the_memory_store_says(engine: Engine) -> None:
    """The same random corpus in both stores; many random filters must select the same chunks."""
    rng = random.Random(11)
    groups = ["ops", "sre", "finance", "dba"]
    components = ["loader", "extractor", "target", "bip"]
    entities = ["T1", "T2", "T3"]
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    chunks = []
    for i in range(60):
        extra: dict[str, Any] = {}
        for key in ("rule_id", "component", "resolution_type"):
            if rng.random() < 0.5:
                extra[key] = (
                    rng.choice(["a", "b", "c"]) if rng.random() < 0.9 else rng.randint(1, 3)
                )  # non-strings never match
        chunks.append(
            make_embedded(
                f"chunk number {i} about loader failures",
                product=rng.choice([PRODUCT_A, PRODUCT_B]),
                ref=f"c{i}",
                groups=rng.sample(groups, rng.randint(0, 3)),
                sensitivity=rng.randint(1, 4),
                doc_type=rng.choice(list(DocType)),
                components=rng.sample(components, rng.randint(0, 2)),
                entities=rng.sample(entities, rng.randint(0, 2)),
                extra=extra,
                updated_at=t0 + timedelta(days=rng.randint(0, 300)),
            )
        )
    mem = MemoryVectorStore()
    await mem.upsert(chunks)
    async with engine.ctx() as store:
        await store.upsert(chunks)
        for _ in range(60):
            kw: dict[str, Any] = {
                "product_ids": frozenset(rng.sample([PRODUCT_A, PRODUCT_B], rng.randint(1, 2))),
                "groups": frozenset(rng.sample(groups, rng.randint(1, 2))),
                "max_sensitivity": rng.randint(1, 4),
            }
            if rng.random() < 0.4:
                kw["doc_types"] = frozenset(rng.sample([d.value for d in DocType], rng.randint(1, 2)))
            if rng.random() < 0.4:
                kw["component_ids"] = frozenset(rng.sample(components, rng.randint(1, 2)))
            if rng.random() < 0.4:
                kw["entity_ids"] = frozenset(rng.sample(entities, rng.randint(1, 2)))
            if rng.random() < 0.4:
                kw["updated_after"] = t0 + timedelta(days=rng.randint(0, 300))
            if rng.random() < 0.4:
                kw["extra_equals"] = tuple(
                    (k, rng.choice(["a", "b", "1"]))
                    for k in rng.sample(["rule_id", "component"], rng.randint(1, 2))
                )
            if rng.random() < 0.4:
                kw["extra_any"] = (
                    ("rule_id", rng.choice(["a", "b"])),
                    ("resolution_type", rng.choice(["b", "c"])),
                )
            f = SearchFilter(**kw)
            want = [h.chunk_id for h in await mem.find(f, 100)]
            got = [h.chunk_id for h in await store.find(f, 100)]
            assert got == want, kw  # same members, same newest-first order
            dense = {
                h.chunk_id for h in await store.search_dense(EMBEDDER._vec("loader failures"), f, 100, 100)
            }
            assert dense == set(want), kw
            keyword = {h.chunk_id for h in await store.search_sparse(*_query("loader failures"), f, 100)}
            assert keyword == set(want), kw


async def test_updated_after_is_exact_to_the_microsecond(engine: Engine) -> None:
    async with engine.ctx() as store:
        moment = datetime(2026, 5, 1, 12, 0, 0, 500, tzinfo=UTC)
        await store.upsert([make_embedded("timestamped", ref="t", updated_at=moment)])
        assert len(await store.find(flt(updated_after=moment), 5)) == 1
        assert await store.find(flt(updated_after=moment + timedelta(microseconds=1)), 5) == []


async def test_scan_pages_by_key_while_the_index_changes(engine: Engine) -> None:
    async with engine.ctx() as store:
        await store.upsert([make_embedded(f"scan {i}", ref=f"s{i}") for i in range(25)])
        seen: list[uuid.UUID] = []
        async for page in store.scan(batch=10):
            seen.extend(p.chunk_id for p in page)
            if len(seen) == 10:
                await store.upsert([make_embedded("late arrival", ref="late")])  # does not break the walk
        assert len(seen) == len(set(seen)) and len(seen) >= 25
        assert seen == sorted(seen, key=str)


async def test_a_scan_stays_on_the_generation_it_started_on(engine: Engine) -> None:
    async with engine.ctx() as store:
        await store.upsert([make_embedded(f"old {i}", ref=f"o{i}") for i in range(6)])
        new = await store.create_generation(f"{store.generation}-next")
        await new.upsert([make_embedded("new one", ref="n")])
        refs: list[str] = []
        async for page in store.scan(batch=2):
            refs.extend(p.payload["external_ref"] for p in page)
            if len(refs) == 2:
                await store.activate_generation(new)  # an activation in the middle of the walk
        assert sorted(refs) == [f"o{i}" for i in range(6)]


# ------------------------------------------------------------------------ built from settings


async def test_the_provider_builds_a_working_store_from_settings(engine: Engine) -> None:
    prefix = f"t_{uuid.uuid4().hex[:10]}"
    settings = Settings(
        env="local",
        auth_disabled=True,
        vector_backend=engine.name,
        metadata_backend="memory",
        embed_backend="fake",
        embed_dim=DIM,
        embed_model="fake-bow",
        vector_url=engine.url,
        vector_index=prefix,
        vector_options={"refresh": "wait_for", "timeout_s": 20},
    )
    ctx = BuildContext()
    store = await providers.build("vector_store", engine.name, settings, ctx)
    try:
        assert isinstance(store, engine.cls) and len(ctx.closers) == 1
        await store.ensure_ready()
        await store.upsert([make_embedded("built from settings", ref="b")])
        assert await store.health() is True
        assert (await store.search_dense(EMBEDDER._vec("built from settings"), flt(), 1, 50))[0].payload[
            "external_ref"
        ] == "b"
    finally:
        await drop_search_engine_indexes(store._client, prefix)
        await ctx.closers[0]()


# ------------------------------------------------------------------------ credentials against a secured Elasticsearch

ELASTIC_PASSWORD = "an-elastic-test-password"


@pytest.fixture(scope="module")
def secured_elasticsearch() -> Iterator[str]:
    """Elasticsearch with security on and plain http (no TLS to configure) and a known ``elastic`` password."""
    if not _docker_ok():
        pytest.skip("needs Docker for a secured Elasticsearch")
    from testcontainers.core.container import DockerContainer

    with (
        DockerContainer(ELASTICSEARCH_IMAGE)
        .with_exposed_ports(9200)
        .with_env("discovery.type", "single-node")
        .with_env("xpack.security.enabled", "true")
        .with_env("xpack.security.http.ssl.enabled", "false")
        .with_env("ELASTIC_PASSWORD", ELASTIC_PASSWORD)
        .with_env("xpack.ml.enabled", "false")
        .with_env("ingest.geoip.downloader.enabled", "false")
        .with_env(*NO_DISK_WATERMARK)
        .with_env("ES_JAVA_OPTS", "-Xms512m -Xmx512m") as c
    ):
        url = f"http://{c.get_container_host_ip()}:{c.get_exposed_port(9200)}"
        wait_for_search_engine(url, auth=("elastic", ELASTIC_PASSWORD))
        yield url


async def _api_key(url: str, indices: list[str] | None, cluster: list[str]) -> str:
    import httpx

    body: dict[str, Any] = {"name": f"aegis-{uuid.uuid4().hex[:6]}"}
    if indices is not None:
        body["role_descriptors"] = {
            "kb": {"cluster": cluster, "indices": [{"names": indices, "privileges": ["all"]}]}
        }
    async with httpx.AsyncClient(base_url=url, auth=("elastic", ELASTIC_PASSWORD)) as admin:
        reply = await admin.post("/_security/api_key", json=body)
        reply.raise_for_status()
        return str(reply.json()["encoded"])


async def test_basic_authentication_against_a_secured_cluster(secured_elasticsearch: str) -> None:
    url = secured_elasticsearch
    prefix = f"t_{uuid.uuid4().hex[:10]}"
    kw: dict[str, Any] = {
        "index": prefix,
        "model": "fake-bow",
        "version": 1,
        "dim": DIM,
        "options": {"timeout_s": 120},  # password hashing on a loaded machine is slow
    }
    anonymous = ElasticsearchStore.from_url(url, **kw)
    with pytest.raises(
        ProviderError, match=r"rejected the credentials \(HTTP 401\).*AEGIS_KB_VECTOR_USERNAME"
    ):
        await anonymous.ensure_ready()
    assert await anonymous.health() is False
    wrong = ElasticsearchStore.from_url(url, username="elastic", password="not-the-password", **kw)
    with pytest.raises(ProviderError, match=r"rejected the credentials \(HTTP 401\)") as info:
        await wrong.ensure_ready()
    assert "not-the-password" not in str(info.value) and ELASTIC_PASSWORD not in str(info.value)
    assert await wrong.health() is False
    right = ElasticsearchStore.from_url(url, username="elastic", password=ELASTIC_PASSWORD, **kw)
    try:
        await right.ensure_ready()
        await right.upsert([make_embedded("secured cluster text", ref="s")])
        assert (await right.search_dense(EMBEDDER._vec("secured cluster text"), flt(), 1, 50))[0].payload[
            "external_ref"
        ] == "s"
        assert await right.health() is True and await right.count() == 1
    finally:
        await drop_search_engine_indexes(right._client, prefix)
        for s in (anonymous, wrong, right):
            await s.aclose()


async def test_api_keys_against_a_secured_cluster(secured_elasticsearch: str) -> None:
    url = secured_elasticsearch
    prefix = f"t_{uuid.uuid4().hex[:10]}"
    kw: dict[str, Any] = {
        "index": prefix,
        "model": "fake-bow",
        "version": 1,
        "dim": DIM,
        "options": {"timeout_s": 120},  # password hashing on a loaded machine is slow
    }
    # a key that may do everything on its own indexes and nothing else (no cluster privileges at all)
    scoped = ElasticsearchStore.from_url(url, api_key=await _api_key(url, [f"{prefix}*"], []), **kw)
    stranger = ElasticsearchStore.from_url(url, api_key=await _api_key(url, ["not-ours*"], []), **kw)
    bogus = ElasticsearchStore.from_url(url, api_key=b64encode(b"bogus:key").decode(), **kw)
    try:
        await scoped.ensure_ready()  # cannot read the version, so it skips the check, but works
        await scoped.upsert([make_embedded("scoped key text", ref="k")])
        assert (await scoped.search_dense(EMBEDDER._vec("scoped key text"), flt(), 1, 50))[0].payload[
            "external_ref"
        ] == "k"
        assert (
            await scoped.health() is True
        )  # without the cluster monitor privilege the alias lookup answers instead
        new = await scoped.create_generation(f"{prefix}__next")
        await scoped.activate_generation(new)  # the alias swap needs only `manage` on the indexes
        assert await scoped.count() == 0
        with pytest.raises(ProviderError, match=r"HTTP 403.*lack a privilege"):
            await stranger.ensure_ready()
        with pytest.raises(ProviderError, match=r"rejected the credentials \(HTTP 401\)"):
            await bogus.ensure_ready()
    finally:
        await drop_search_engine_indexes(scoped._client, prefix)
        for s in (scoped, stranger, bogus):
            await s.aclose()
