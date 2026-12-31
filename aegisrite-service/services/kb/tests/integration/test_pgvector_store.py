"""pgvector-specific behaviour beyond the shared contract: layout, generations, the iterative scan,
identifier safety, privileges, concurrency and agreement with the in-memory filter semantics."""

from __future__ import annotations

import asyncio
import random
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url

from aegis_kb import providers
from aegis_kb.config import Settings
from aegis_kb.domain import DocType
from aegis_kb.embedding import FakeEmbedder
from aegis_kb.errors import DependencyUnavailable, ProviderError
from aegis_kb.ingest.reindex import build_generation
from aegis_kb.providers.registry import BuildContext
from aegis_kb.vectorstore import MemoryVectorStore, SearchFilter, VectorStore
from aegis_kb.vectorstore import pgvector_sql as q
from aegis_kb.vectorstore.pgvector import PgVectorStore
from tests.conftest import POSTGRES_IMAGE, _docker_ok, pgvector_store_ctx
from tests.factories import DIM, EMBEDDER, PRODUCT_A, PRODUCT_B, make_embedded

pytestmark = pytest.mark.integration


def pg(store: VectorStore) -> PgVectorStore:
    assert isinstance(store, PgVectorStore)
    return store


def flt(**kw: Any) -> SearchFilter:
    base: dict[str, Any] = {
        "product_ids": frozenset({PRODUCT_A}),
        "groups": frozenset({"ops"}),
        "max_sensitivity": 2,
    }
    base.update(kw)
    return SearchFilter(**base)


def sibling(store: PgVectorStore, url: str, **kw: Any) -> PgVectorStore:
    """Another process's view of the same table: a second store with its own pool."""
    args: dict[str, Any] = {
        "schema": "public",
        "table": store._base,
        "model": "fake-bow",
        "version": 1,
        "dim": DIM,
        "hnsw_m": 16,
        "hnsw_ef_construct": 64,
    }
    return PgVectorStore.from_url(url, **{**args, **kw})


async def scalar(store: PgVectorStore, sql: str, **params: Any) -> Any:
    async with store._engine.begin() as conn:
        return (await conn.execute(text(sql), params)).scalar_one()


# ------------------------------------------------------------------------ naming and identifiers


def test_physical_names_are_deterministic_and_safe() -> None:
    assert q.physical_name("kb_chunks", "BAAI/bge-m3", 2) == "kb_chunks__baai_bge_m3_v2"
    assert q.physical_name("kb_chunks", "  Qwen3 Embedding 0.6B ", 1) == "kb_chunks__qwen3_embedding_0_6b_v1"
    long = q.physical_name("a" * 41, "m" * 80, 3)
    assert len(long) <= 63 and long == q.physical_name("a" * 41, "m" * 80, 3)
    assert long != q.physical_name("a" * 41, "m" * 79 + "x", 3)  # the hash keeps shortened names apart


def test_generation_names_always_stay_under_the_table_prefix() -> None:
    assert q.generation_table("kb", "kb__baai-bge-m3_v2") == "kb__baai_bge_m3_v2"  # a Qdrant-style name
    assert q.generation_table("kb", "users") == "kb__users"  # never a table that is not ours
    assert (
        q.generation_table("kb", q.generation_table("kb", "My Model; v2")) == "kb__my_model_v2"
    )  # idempotent
    assert len(q.generation_table("kb", "x" * 200)) <= 63


@pytest.mark.parametrize(
    "bad", ["x; drop table y", 'a"b', "Kb_Chunks", "1abc", "a" * 42, "", "kb chunks", "kb-chunks"]
)
def test_identifiers_from_the_environment_are_validated(bad: str) -> None:
    for kw in ({"table": bad}, {"schema": bad}):
        with pytest.raises(ProviderError, match="not a usable name"):
            PgVectorStore.from_url("postgresql://u:p@localhost/db", model="m", version=1, dim=8, **kw)


def test_the_provider_refuses_a_hostile_table_name_before_touching_the_database() -> None:
    s = Settings(
        env="local",
        auth_disabled=True,
        vector_backend="pgvector",
        metadata_backend="memory",
        embed_backend="fake",
        embed_dim=8,
        pgvector_table="x; drop table y",
    )
    with pytest.raises(ProviderError, match="AEGIS_KB_PGVECTOR_TABLE"):
        asyncio.run(providers.build("vector_store", "pgvector", s, BuildContext()))


def test_options_and_dimension_are_validated() -> None:
    url = "postgresql://u:p@localhost/db"
    with pytest.raises(ProviderError, match="iterative_scan"):
        PgVectorStore.from_url(url, model="m", version=1, dim=8, options={"iterative_scan": "sometimes"})
    with pytest.raises(ProviderError, match="unknown key"):
        PgVectorStore.from_url(url, model="m", version=1, dim=8, options={"ef": 1})
    with pytest.raises(ProviderError, match="4000"):
        PgVectorStore.from_url(url, model="m", version=1, dim=4096)


def test_literals_fold_term_indexes_and_respect_the_index_limit() -> None:
    assert q.sparse_literal([], []) is None
    assert (
        q.sparse_literal([5, 5 + q.SPARSE_DIM], [1.0, 2.5]) == f"{{6:2.5}}/{q.SPARSE_DIM}"
    )  # a collision keeps the max
    assert q.sparse_literal([4_294_967_295], [1.0]) is not None  # 32-bit hashes fit after folding
    many = q.sparse_literal(list(range(1, 1501)), [float(i) for i in range(1, 1501)])
    assert (
        many is not None and many.count(":") == q.MAX_SPARSE_NNZ and "1501:1500" in many and ":1}" not in many
    )
    assert q.vector_literal([1.0, -0.5]) == "[1,-0.5]"


# ------------------------------------------------------------------------ layout


async def test_table_layout(pgvector_url: str) -> None:
    async with pgvector_store_ctx(pgvector_url) as store:
        s = pg(store)
        table = s.generation
        assert table == f"{s._base}__fake_bow_v1"
        assert await scalar(s, "SELECT extversion FROM pg_extension WHERE extname = 'vector'") >= "0.8"
        rows = await scalar(
            s,
            "SELECT json_object_agg(attname, format_type(atttypid, atttypmod)) FROM pg_attribute "
            "WHERE attrelid = to_regclass(:t) AND attnum > 0 AND NOT attisdropped",
            t=f"public.{table}",
        )
        assert rows["embedding"] == "halfvec(64)" and rows["sparse"] == f"sparsevec({q.SPARSE_DIM})"
        assert rows["chunk_id"] == "uuid" and rows["product_id"] == "uuid" and rows["document_id"] == "uuid"
        assert rows["acl_groups"] == "text[]" and rows["sensitivity"] == "smallint"
        assert rows["updated_at"] == "timestamp with time zone" and rows["payload"] == "jsonb"
        assert rows["component_ids"] == "text[]" and rows["entity_ids"] == "text[]"
        for column in q.EXTRA_COLUMNS.values():
            assert rows[column] == "text"

        defs = {
            r[0].removeprefix(f"{table}_"): r[1]
            for r in (
                await _all(s, "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = :t", t=table)
            )
            if r[0] != f"{table}_pkey"
        }
        assert "USING hnsw (embedding halfvec_cosine_ops)" in defs["dense"]
        assert "m='16'" in defs["dense"] and "ef_construction='64'" in defs["dense"]
        assert "USING hnsw (sparse sparsevec_ip_ops)" in defs["sparse"]
        assert "(product_id, document_id)" in defs["doc"]
        assert "USING gin (acl_groups)" in defs["acl"] and "updated_at DESC" in defs["updated"]
        for column in q.EXTRA_COLUMNS.values():
            assert column in defs

        pointer = await _all(s, f'SELECT generation FROM public."{s._base}__active"')
        assert pointer == [(table,)]


async def _all(s: PgVectorStore, sql: str, **params: Any) -> list[Any]:
    async with s._engine.begin() as conn:
        return [tuple(r) for r in (await conn.execute(text(sql), params)).all()]


async def test_the_hnsw_settings_come_from_the_configuration(pgvector_url: str) -> None:
    async with pgvector_store_ctx(pgvector_url) as base:
        other = sibling(pg(base), pgvector_url, table=f"{pg(base)._base}_m", hnsw_m=24, hnsw_ef_construct=100)
        try:
            await other.ensure_ready()
            indexdef = await scalar(
                other,
                "SELECT indexdef FROM pg_indexes WHERE tablename = :t AND indexname LIKE '%_dense'",
                t=other.generation,
            )
            assert "m='24'" in indexdef and "ef_construction='100'" in indexdef
        finally:
            async with other._engine.begin() as conn:
                await conn.execute(
                    text(f'DROP TABLE public."{other.generation}", public."{other._base}__active"')
                )
            await other.aclose()


async def test_options_reach_the_hnsw_session_settings(pgvector_url: str) -> None:
    async with pgvector_store_ctx(
        pgvector_url, options={"iterative_scan": "strict_order", "max_scan_tuples": 777}
    ) as store:
        s = pg(store)
        async with s._engine.begin() as conn:
            await s._tuned(conn, 55)
            got = [
                (await conn.execute(text("SELECT current_setting(:n)"), {"n": n})).scalar_one()
                for n in ("hnsw.ef_search", "hnsw.iterative_scan", "hnsw.max_scan_tuples")
            ]
        assert got == ["55", "strict_order", "777"]
    async with pgvector_store_ctx(
        pgvector_url
    ) as store:  # the default is relaxed_order, and the setting is per query
        s = pg(store)
        async with s._engine.begin() as conn:
            await s._tuned(conn, 5000)  # clamped to pgvector's maximum
            assert (
                await conn.execute(text("SELECT current_setting('hnsw.ef_search')"))
            ).scalar_one() == "1000"
            assert (
                await conn.execute(text("SELECT current_setting('hnsw.iterative_scan')"))
            ).scalar_one() == "relaxed_order"
        assert await scalar(s, "SELECT current_setting('hnsw.iterative_scan', true)") in (
            None,
            "off",
        )  # no leak


# ------------------------------------------------------------------------ restart and dimension


async def test_restart_reuses_the_layout_and_checks_the_dimension(pgvector_url: str) -> None:
    async with pgvector_store_ctx(pgvector_url) as store:
        s = pg(store)
        await s.upsert([make_embedded("persisted text", ref="p")])
        again = sibling(s, pgvector_url)
        await again.ensure_ready()  # a second process starting up
        assert await again.count() == 1 and again.generation == s.generation
        wrong = sibling(s, pgvector_url, model="other", dim=1024)
        with pytest.raises(
            DependencyUnavailable, match="64-dim vectors.*configured for 1024.*aegis-kb reindex"
        ):
            await wrong.ensure_ready()  # a model change must go through a reindex, never silently
        await again.aclose()
        await wrong.aclose()


async def test_first_start_by_several_workers_at_once(pgvector_url: str) -> None:
    async with pgvector_store_ctx(pgvector_url) as store:
        s = pg(store)
        fresh_table = f"{s._base}_race"
        workers = [sibling(s, pgvector_url, table=fresh_table) for _ in range(6)]
        try:
            await asyncio.gather(*(w.ensure_ready() for w in workers))
            assert {w.generation for w in workers} == {workers[0].generation}
        finally:
            async with s._engine.begin() as conn:
                await conn.execute(
                    text(f'DROP TABLE public."{workers[0].generation}", public."{fresh_table}__active"')
                )
            for w in workers:
                await w.aclose()


async def test_unreachable_server_is_a_dependency_error() -> None:
    s = PgVectorStore.from_url("postgresql+asyncpg://u:p@127.0.0.1:1/x", model="m", version=1, dim=8)
    assert await s.health() is False
    with pytest.raises(DependencyUnavailable):
        await s.ensure_ready()
    with pytest.raises(DependencyUnavailable):
        await s.count()
    await s.aclose()


# ------------------------------------------------------------------------ generations


async def test_generation_switch_is_atomic_for_a_reader_that_keeps_working(pgvector_url: str) -> None:
    async with pgvector_store_ctx(pgvector_url) as store:
        s = pg(store)
        old_refs = {f"old{i}" for i in range(6)}
        await s.upsert([make_embedded(f"completely old text {i}", ref=f"old{i}") for i in range(6)])
        old = s.generation
        new = await s.create_generation(f"{old}-next")
        assert new.generation == f"{old}_next" and new.generation != old
        await new.upsert([make_embedded("completely new generation text", ref="n")])
        assert await s.count() == 6 and await new.count() == 1  # the new one is readable before it is active

        reader = sibling(s, pgvector_url)  # another process serving traffic while the switch happens
        seen: list[set[str]] = []
        stop = asyncio.Event()

        async def read_loop() -> None:
            while not stop.is_set():
                hits = await reader.search_dense(EMBEDDER._vec("completely old text"), flt(), 10, 100)
                seen.append({h.payload["external_ref"] for h in hits})

        task = asyncio.create_task(read_loop())
        await asyncio.sleep(0.2)
        await s.activate_generation(new)
        await asyncio.sleep(0.3)
        stop.set()
        await task
        assert s.generation == new.generation
        assert old_refs in seen and {"n"} in seen  # the reader saw both generations ...
        assert all(refs in (old_refs, {"n"}) for refs in seen)  # ... and never a mixture, an error or nothing
        assert await reader.count() == 1

        with pytest.raises(ValueError, match="active"):
            await s.drop_generation(s.generation)
        await s.drop_generation(old)
        assert await scalar(s, "SELECT to_regclass(:t) IS NULL", t=f"public.{old}") is True
        await reader.aclose()


async def test_drop_generation_can_only_touch_generation_tables(pgvector_url: str) -> None:
    async with pgvector_store_ctx(pgvector_url) as store:
        s = pg(store)
        async with s._engine.begin() as conn:
            await conn.execute(text("CREATE TABLE decoy_not_ours (id int)"))
        try:
            await s.drop_generation("decoy_not_ours")  # becomes <table>__decoy_not_ours, which does not exist
            await s.drop_generation('x"; DROP TABLE decoy_not_ours; --')
            assert await scalar(s, "SELECT to_regclass('public.decoy_not_ours') IS NOT NULL") is True
            with pytest.raises(ValueError, match="reserved"):
                await s.create_generation("active")
        finally:
            async with s._engine.begin() as conn:
                await conn.execute(text("DROP TABLE IF EXISTS decoy_not_ours"))


async def test_creating_an_existing_generation_is_refused(pgvector_url: str) -> None:
    async with pgvector_store_ctx(pgvector_url) as store:
        s = pg(store)
        await s.create_generation("again")
        with pytest.raises(ValueError, match="already exists"):
            await s.create_generation("again")


async def test_reindex_to_a_different_dimension_with_an_atomic_switch(pgvector_url: str) -> None:
    async with pgvector_store_ctx(pgvector_url) as store:
        s = pg(store)
        emb = FakeEmbedder(dim=64)
        await s.upsert(
            [make_embedded(f"fusion table retry number {i}", ref=f"r{i}", embedder=emb) for i in range(5)]
        )
        old = s.generation
        new_embedder = FakeEmbedder(dim=96, model="fake-bow-96", version=2)
        result = await build_generation(s, new_embedder, name=f"{old}-v2", batch=2)
        assert result.points == 5
        assert (
            await scalar(
                s,
                "SELECT format_type(atttypid, atttypmod) FROM pg_attribute WHERE attrelid = to_regclass(:t) AND attname = 'embedding'",
                t=f"public.{result.generation.generation}",
            )
            == "halfvec(96)"
        )
        assert (
            await scalar(s, f'SELECT generation FROM public."{s._base}__active"') == old
        )  # not switched yet

        f = flt()
        pinned = await result.generation.search_dense(
            new_embedder._vec("fusion table retry number 3"), f, 3, 64
        )
        assert (
            pinned[0].payload["embed_model"] == "fake-bow-96"
        )  # the new generation answers before activation

        await s.activate_generation(result.generation)
        assert s.generation == result.generation.generation
        assert await scalar(s, f'SELECT generation FROM public."{s._base}__active"') == s.generation
        assert await s.count() == 5
        top = await s.search_dense(new_embedder._vec("fusion table retry number 3"), f, 1, 64)
        assert top[0].payload["external_ref"] == "r3"
        await s.drop_generation(old)
        assert await scalar(s, "SELECT to_regclass(:t) IS NULL", t=f"public.{old}") is True


# ------------------------------------------------------------------------ writes


async def test_set_acl_changes_visibility_without_touching_the_embedding(pgvector_url: str) -> None:
    async with pgvector_store_ctx(pgvector_url) as store:
        s = pg(store)
        c = make_embedded("rotate the staging purge schedule", ref="acl", groups=["ops"], sensitivity=1)
        await s.upsert([c])
        probe = "SELECT embedding::text, sparse::text FROM public.{t} WHERE chunk_id = :c"
        before = await _all(s, probe.format(t=f'"{s.generation}"'), c=c.chunk.chunk_id)
        await s.set_acl(PRODUCT_A, c.chunk.document_id, ["finance", "sre"], 3)
        assert await _all(s, probe.format(t=f'"{s.generation}"'), c=c.chunk.chunk_id) == before
        columns = await _all(
            s,
            f"SELECT acl_groups, sensitivity, payload->'acl_groups', payload->'sensitivity' FROM public.\"{s.generation}\"",
        )
        assert columns == [
            (["finance", "sre"], 3, ["finance", "sre"], 3)
        ]  # the filter columns and the payload agree
        assert await s.find(flt(), 5) == []
        (hit,) = await s.find(flt(groups=frozenset({"sre"}), max_sensitivity=3), 5)
        assert hit.payload["acl_groups"] == ["finance", "sre"] and hit.payload["content"] == c.chunk.content


async def test_concurrent_upserts_of_overlapping_chunks_neither_deadlock_nor_fail(pgvector_url: str) -> None:
    async with pgvector_store_ctx(pgvector_url) as store:
        s = pg(store)
        rng = random.Random(7)

        def batch(worker: int) -> list[Any]:
            chunks = [
                make_embedded(
                    f"chunk {i} written by worker {worker}", ref="shared-doc", ordinal=i, version=f"v{worker}"
                )
                for i in range(30)
            ]
            rng.shuffle(chunks)  # every worker walks the same rows in a different order
            return chunks

        batches = [batch(w) for w in range(16)]
        await asyncio.gather(*(s.upsert(b) for b in batches))
        assert await s.count() == 30  # deterministic chunk ids: all writers hit the same 30 rows
        rows = await _all(
            s, f"SELECT payload->>'content', payload->>'doc_version' FROM public.\"{s.generation}\""
        )
        assert all(
            content.endswith(f"worker {version[1:]}") for content, version in rows
        )  # no row mixes writers
        await s.delete_stale(PRODUCT_A, make_embedded("x", ref="shared-doc").chunk.document_id, "v-none")
        assert await s.count() == 0


async def test_upsert_is_one_transaction(pgvector_url: str) -> None:
    async with pgvector_store_ctx(pgvector_url) as store:
        s = pg(store)
        good = make_embedded("fine", ref="ok")
        bad = make_embedded("wrong size", ref="bad", embedder=FakeEmbedder(dim=96))
        with pytest.raises(DependencyUnavailable, match="expected 64 dimensions.*aegis-kb reindex"):
            await s.upsert([good, bad])
        assert await s.count() == 0  # nothing of the failed batch is visible


async def test_a_chunk_with_thousands_of_terms_is_stored_and_found(pgvector_url: str) -> None:
    async with pgvector_store_ctx(pgvector_url) as store:
        s = pg(store)
        ec = make_embedded("many terms", ref="big")
        rng = random.Random(1)
        indices = sorted(rng.sample(range(2**32), 1500))
        values = [1.0 + (i % 7) for i in range(1500)]
        await s.upsert([ec.model_copy(update={"sparse_indices": indices, "sparse_values": values})])
        heaviest = indices[values.index(7.0)]
        hits = await s.search_sparse([heaviest], [1.0], flt(), 5)
        assert [h.payload["external_ref"] for h in hits] == ["big"] and hits[0].score == pytest.approx(7.0)
        assert await s.search_sparse([2**32 - 5], [1.0], flt(), 5) == []  # a term the chunk does not have


# ------------------------------------------------------------------------ filters and ranking


async def test_a_selective_filter_among_many_products_still_returns_the_limit(pgvector_url: str) -> None:
    async with pgvector_store_ctx(pgvector_url) as store:
        s = pg(store)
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
        await s.upsert(crowd)
        await s.upsert(mine)

        hits = await s.search_dense(
            query, flt(), 5, 40
        )  # ef_search 40: all 40 nearest rows belong to other products
        assert {h.payload["external_ref"] for h in hits} == {f"t{i}" for i in range(5)}
        assert [h.score for h in hits] == sorted((h.score for h in hits), reverse=True)

        # the mechanism: with statistics the planner answers this query from the btree index, so take that index
        # away to force the HNSW path. Without an iterative scan the index hands over 40 candidates, all of them
        # other products', and the filter removes every one
        async with s._engine.begin() as conn:
            await conn.execute(text(f'DROP INDEX public."{q.index_name(s.generation, "doc")}"'))
            await conn.execute(text("ANALYZE"))
        where, params = q.filter_sql(flt())
        sql = q.dense_sql(f'public."{s.generation}"', where)

        async def forced(mode: str) -> int:
            async with s._engine.begin() as conn:
                for name, value in (
                    ("enable_seqscan", "off"),
                    ("enable_bitmapscan", "off"),
                    ("hnsw.ef_search", "40"),
                    ("hnsw.iterative_scan", mode),
                ):
                    await conn.execute(text("SELECT set_config(:n, :v, true)"), {"n": name, "v": value})
                rows = await conn.execute(text(sql), {**params, "q": q.vector_literal(query), "n": 5})
                return len(rows.all())

        assert await forced("relaxed_order") == 5
        assert await forced("strict_order") == 5
        assert await forced("off") < 5


async def test_limit_above_ef_still_returns_the_limit(pgvector_url: str) -> None:
    async with pgvector_store_ctx(pgvector_url) as store:
        await store.upsert([make_embedded(f"row {i}", ref=f"r{i}") for i in range(60)])
        assert len(await store.search_dense(EMBEDDER._vec("row"), flt(), 50, 10)) == 50


async def test_scores_are_on_the_same_scale_as_the_other_stores(pgvector_url: str) -> None:
    async with pgvector_store_ctx(pgvector_url) as store:
        mem = MemoryVectorStore()
        chunks = [
            make_embedded(t, ref=f"s{i}")
            for i, t in enumerate(
                ("kafka consumer lag grows", "staging disk is full", "ORA-12899 value too large")
            )
        ]
        await store.upsert(chunks)
        await mem.upsert(chunks)
        query = EMBEDDER._vec("kafka lag")
        got = await store.search_dense(query, flt(), 3, 100)
        want = await mem.search_dense(query, flt(), 3, 100)
        assert [h.chunk_id for h in got] == [h.chunk_id for h in want]  # cosine similarity, higher is better
        for g, w in zip(got, want, strict=True):
            assert g.score == pytest.approx(w.score, abs=2e-3)  # halfvec rounds to ~3 digits
        assert all(-1.0 <= h.score <= 1.0 for h in got)
        sparse = await store.search_sparse(*_query("ORA-12899"), flt(), 3)
        assert sparse and sparse[0].score > 0 and sparse[0].payload["external_ref"] == "s2"


def _query(text_: str) -> tuple[list[int], list[float]]:
    from aegis_kb.embedding import encode_query

    return encode_query(text_)


async def test_filters_mean_exactly_what_the_memory_store_says(pgvector_url: str) -> None:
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
    async with pgvector_store_ctx(pgvector_url) as store:
        await store.upsert(chunks)
        for _ in range(80):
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


async def test_scan_pages_by_key_while_the_table_changes(pgvector_url: str) -> None:
    async with pgvector_store_ctx(pgvector_url) as store:
        await store.upsert([make_embedded(f"scan {i}", ref=f"s{i}") for i in range(25)])
        seen: list[uuid.UUID] = []
        async for page in store.scan(batch=10):
            seen.extend(p.chunk_id for p in page)
            if len(seen) == 10:
                await store.upsert(
                    [make_embedded("late arrival", ref="late")]
                )  # does not break the keyset walk
        assert len(seen) == len(set(seen)) and len(seen) >= 25
        assert seen == sorted(seen, key=str)


# ------------------------------------------------------------------------ how it is built from settings


async def test_the_metadata_pool_is_reused_and_an_own_pool_is_closed(pgvector_url: str) -> None:
    from aegis_kb.db.pg import make_engine

    s = Settings(
        env="local",
        auth_disabled=True,
        vector_backend="pgvector",
        metadata_backend="memory",
        embed_backend="fake",
        embed_dim=64,
        embed_model="fake-bow",
        pgvector_table=f"t_{uuid.uuid4().hex[:8]}",
        vector_options={"iterative_scan": "off"},
    )
    shared = make_engine(s, url=pgvector_url)
    ctx = BuildContext(shared={"pg_engine": shared})
    reused = await providers.build("vector_store", "pgvector", s, ctx)
    try:
        assert reused._engine is shared and ctx.closers == []  # the metadata repository closes its own pool
        await reused.ensure_ready()
        assert reused._iterative == "off" and await reused.health() is True
    finally:
        async with shared.begin() as conn:
            await conn.execute(
                text(
                    f'DROP TABLE IF EXISTS public."{reused.generation}", public."{s.pgvector_table}__active"'
                )
            )
        await shared.dispose()

    own_ctx = BuildContext()
    own = await providers.build(
        "vector_store",
        "pgvector",
        s.model_copy(update={"pgvector_url": pgvector_url.replace("+asyncpg", "")}),
        own_ctx,
    )
    assert own._engine is not shared and len(own_ctx.closers) == 1
    assert await own.health() is True
    await own_ctx.closers[0]()


# ------------------------------------------------------------------------ privileges and extension


def _role_url(url: str, role: str, password: str) -> str:
    return make_url(url).set(username=role, password=password).render_as_string(hide_password=False)


async def test_a_dml_only_role_can_run_against_a_layout_a_dba_created(pgvector_url: str) -> None:
    async with pgvector_store_ctx(pgvector_url) as store:
        admin = pg(store)
        if await scalar(admin, "SELECT rolsuper FROM pg_roles WHERE rolname = current_user") is not True:
            pytest.skip("needs a superuser to create a role")
        role = f"kb_dml_{uuid.uuid4().hex[:8]}"
        async with admin._engine.begin() as conn:
            await conn.execute(text(f"CREATE ROLE {role} LOGIN PASSWORD 'pw' NOSUPERUSER"))
        try:
            table = f"{admin._base}_dml"
            app = sibling(admin, _role_url(pgvector_url, role, "pw"), table=table)
            # no layout yet and no CREATE right: the message tells the DBA exactly what to grant
            with pytest.raises(ProviderError, match="GRANT USAGE, CREATE ON SCHEMA"):
                await app.ensure_ready()

            dba = sibling(admin, pgvector_url, table=table)
            await dba.ensure_ready()  # what the DBA runs once
            async with admin._engine.begin() as conn:
                await conn.execute(
                    text(
                        f'GRANT SELECT, INSERT, UPDATE, DELETE ON public."{dba.generation}", public."{table}__active" TO {role}'
                    )
                )
            await app.ensure_ready()  # creates nothing, needs only DML
            await app.upsert([make_embedded("least privilege works", ref="dml")])
            assert len(await app.search_dense(EMBEDDER._vec("least privilege"), flt(), 5, 50)) == 1
            await app.set_acl(PRODUCT_A, make_embedded("x", ref="dml").chunk.document_id, ["sre"], 1)
            assert await app.find(flt(), 5) == []
            await app.aclose()
            await dba.aclose()
            async with admin._engine.begin() as conn:
                await conn.execute(text(f'DROP TABLE public."{dba.generation}", public."{table}__active"'))
        finally:
            async with admin._engine.begin() as conn:
                await conn.execute(text(f"DROP OWNED BY {role}"))
                await conn.execute(text(f"DROP ROLE {role}"))


@pytest.fixture(scope="module")
def plain_postgres_url() -> Iterator[str]:
    if not _docker_ok():
        pytest.skip("needs Docker for a PostgreSQL without pgvector")
    from testcontainers.postgres import PostgresContainer

    with PostgresContainer(
        POSTGRES_IMAGE, username="aegis", password="aegis", dbname="aegis", driver="asyncpg"
    ) as c:
        yield c.get_connection_url()


async def test_ensure_ready_names_the_one_time_dba_step_when_the_extension_is_missing(
    plain_postgres_url: str,
) -> None:
    store = PgVectorStore.from_url(plain_postgres_url, model="m", version=1, dim=8)
    try:
        with pytest.raises(ProviderError, match=r"CREATE EXTENSION vector;") as info:
            await store.ensure_ready()
        assert "0.8" in info.value.detail and "not installed" in info.value.detail
        assert await store.health() is True  # the database itself is fine; only the extension is missing
    finally:
        await store.aclose()
