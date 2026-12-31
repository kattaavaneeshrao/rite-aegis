"""The VectorStore contract. Every backend (memory today, Qdrant, pgvector next) must pass this
whole file unchanged; that is what makes the later move to pgvector a local change."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from aegis_kb import ids
from aegis_kb.domain import DocType
from aegis_kb.embedding import encode_query
from aegis_kb.errors import PolicyDenied
from aegis_kb.vectorstore import MemoryVectorStore, SearchFilter, VectorStore
from tests.factories import DIM, EMBEDDER, PRODUCT_A, PRODUCT_B, make_embedded


def flt(**kw: object) -> SearchFilter:
    base: dict[str, object] = {
        "product_ids": frozenset({PRODUCT_A}),
        "groups": frozenset({"ops"}),
        "max_sensitivity": 2,
    }
    base.update(kw)
    return SearchFilter(**base)  # type: ignore[arg-type]


async def dense(store: VectorStore, query: str, f: SearchFilter, limit: int = 10):  # type: ignore[no-untyped-def]
    return await store.search_dense(EMBEDDER._vec(query), f, limit, 100)


async def sparse(store: VectorStore, query: str, f: SearchFilter, limit: int = 10):  # type: ignore[no-untyped-def]
    idx, vals = encode_query(query)
    return await store.search_sparse(idx, vals, f, limit)


TEXTS = {
    "bip": "Fusion BI Publisher returned HTTP 502 Bad Gateway for one table extract; re-queue the table",
    "disk": "Staging filesystem is 80 percent full; purge staging files older than two days",
    "ddl": "ORA-12899 value too large for column: DBA widens the target column and re-syncs the window",
    "lag": "Kafka consumer lag keeps growing; check the loader is running and the target database is not slow",
}


async def seed(store: VectorStore) -> dict[str, uuid.UUID]:
    chunks = [make_embedded(t, ref=name) for name, t in TEXTS.items()]
    await store.upsert(chunks)
    return {name: c.chunk.chunk_id for name, c in zip(TEXTS, chunks, strict=True)}


async def test_dense_and_sparse_find_the_relevant_chunk(store: VectorStore) -> None:
    cid = await seed(store)
    d = await dense(store, "502 bad gateway on a table extract", flt())
    assert d[0].chunk_id == cid["bip"] and d[0].score >= d[-1].score
    s = await sparse(store, "ORA-12899", flt())
    assert [h.chunk_id for h in s][:1] == [cid["ddl"]]
    assert (await sparse(store, "kubernetes", flt())) == []  # no term overlap: no hits
    assert len(await dense(store, "anything", flt(), limit=2)) == 2


async def test_payload_roundtrips(store: VectorStore) -> None:
    await store.upsert(
        [
            make_embedded(
                "alpha text",
                ref="r1",
                components=["c1"],
                entities=["E1"],
                extra={"rule_id": "F01", "files_changed": ["a.py"]},
                title="T",
            )
        ]
    )
    (hit,) = await dense(store, "alpha text", flt())
    p = hit.payload
    assert p["content"] == "alpha text" and p["title"] == "T" and p["external_ref"] == "r1"
    assert p["component_ids"] == ["c1"] and p["entity_ids"] == ["E1"]
    assert p["extra"] == {"rule_id": "F01", "files_changed": ["a.py"]}
    assert p["doc_type"] == "runbook" and p["embed_model"] == "fake-bow" and p["doc_version"] == "v1"


async def test_upsert_is_idempotent(store: VectorStore) -> None:
    await seed(store)
    await seed(store)
    assert await store.count() == len(TEXTS)


# ------------------------------------------------------------------------ security filters


async def test_products_never_leak_into_each_other(store: VectorStore) -> None:
    await store.upsert([make_embedded("shared secret runbook text", product=PRODUCT_A, ref="a")])
    await store.upsert([make_embedded("shared secret runbook text", product=PRODUCT_B, ref="b")])
    for fn in (dense, sparse):
        a = await fn(store, "shared secret runbook text", flt())
        b = await fn(store, "shared secret runbook text", flt(product_ids=frozenset({PRODUCT_B})))
        both = await fn(
            store, "shared secret runbook text", flt(product_ids=frozenset({PRODUCT_A, PRODUCT_B}))
        )
        assert {h.payload["product_id"] for h in a} == {str(PRODUCT_A)}
        assert {h.payload["product_id"] for h in b} == {str(PRODUCT_B)}
        assert len(both) == 2
    assert {h.payload["product_id"] for h in await store.find(flt(), 10)} == {str(PRODUCT_A)}


async def test_acl_groups_and_sensitivity_ceiling_apply_before_ranking(store: VectorStore) -> None:
    await store.upsert(
        [
            make_embedded("restricted finance runbook", ref="fin", groups=["finance"], sensitivity=1),
            make_embedded("restricted ops runbook", ref="ops", groups=["ops", "sre"], sensitivity=1),
            make_embedded("confidential ops runbook", ref="hi", groups=["ops"], sensitivity=3),
            make_embedded("open ops runbook", ref="lo", groups=["ops"], sensitivity=2),
        ]
    )
    for fn in (dense, sparse):
        got = {
            h.payload["external_ref"]
            for h in await fn(store, "runbook ops finance", flt(groups=frozenset({"ops"})))
        }
        assert got == {"ops", "lo"}  # not finance (ACL), not hi (sensitivity 3 > ceiling 2)
        got = {
            h.payload["external_ref"]
            for h in await fn(
                store, "runbook ops finance", flt(groups=frozenset({"finance", "sre"}), max_sensitivity=3)
            )
        }
        assert got == {"fin", "ops"}
    # a chunk with no ACL groups is visible to nobody (fail closed)
    await store.upsert([make_embedded("orphan runbook", ref="orphan", groups=[])])
    assert "orphan" not in {h.payload["external_ref"] for h in await dense(store, "orphan runbook", flt())}


def test_filters_cannot_be_built_without_scope() -> None:
    with pytest.raises(PolicyDenied):
        SearchFilter(product_ids=frozenset(), groups=frozenset({"ops"}), max_sensitivity=2)
    with pytest.raises(PolicyDenied):
        SearchFilter(product_ids=frozenset({PRODUCT_A}), groups=frozenset(), max_sensitivity=2)
    with pytest.raises(ValueError):
        SearchFilter(
            product_ids=frozenset({PRODUCT_A}),
            groups=frozenset({"x"}),
            max_sensitivity=2,
            extra_equals=(("content", "x"),),
        )


async def test_metadata_filters(store: VectorStore) -> None:
    await store.upsert(
        [
            make_embedded(
                "loader failure notes",
                ref="old",
                doc_type=DocType.RUNBOOK,
                components=["loader"],
                entities=["T1"],
                updated_at=datetime(2026, 1, 1, tzinfo=UTC),
            ),
            make_embedded(
                "loader failure fix",
                ref="fix",
                doc_type=DocType.FIX,
                components=["loader", "target"],
                entities=["T2"],
                extra={"rule_id": "F19", "resolution_type": "action"},
            ),
            make_embedded(
                "extractor failure fix",
                ref="fix2",
                doc_type=DocType.FIX,
                components=["extractor"],
                extra={"rule_id": "F01"},
            ),
        ]
    )
    refs = lambda hits: {h.payload["external_ref"] for h in hits}  # noqa: E731
    assert refs(await dense(store, "failure", flt(doc_types=frozenset({"fix"})))) == {"fix", "fix2"}
    assert refs(await dense(store, "failure", flt(component_ids=frozenset({"target", "extractor"})))) == {
        "fix",
        "fix2",
    }
    assert refs(await dense(store, "failure", flt(entity_ids=frozenset({"T1"})))) == {"old"}
    assert refs(await dense(store, "failure", flt(updated_after=datetime(2026, 6, 1, tzinfo=UTC)))) == {
        "fix",
        "fix2",
    }
    assert refs(await dense(store, "failure", flt(extra_equals=(("rule_id", "F19"),)))) == {"fix"}
    assert refs(await dense(store, "failure", flt(extra_any=(("rule_id", "F19"), ("rule_id", "F01"))))) == {
        "fix",
        "fix2",
    }
    assert refs(
        await sparse(store, "failure", flt(extra_equals=(("rule_id", "F01"),), doc_types=frozenset({"fix"})))
    ) == {"fix2"}


# ------------------------------------------------------------------------ lifecycle


async def test_delete_stale_supersedes_old_versions(store: VectorStore) -> None:
    await store.upsert([make_embedded(f"part {i} v1", ref="d", ordinal=i, version="v1") for i in range(3)])
    await store.upsert(
        [
            make_embedded("part 0 v2", ref="d", ordinal=0, version="v2"),
            make_embedded("part 1 v2", ref="d", ordinal=1, version="v2"),
        ]
    )
    doc = ids.document_id(make_embedded("x").chunk.source_id, "d")
    await store.delete_stale(PRODUCT_A, doc, "v2")
    assert await store.count() == 2
    contents = {h.payload["content"] for h in await store.find(flt(), 10)}
    assert contents == {"part 0 v2", "part 1 v2"}  # the orphaned third chunk is gone too


async def test_delete_document_and_product(store: VectorStore) -> None:
    await store.upsert(
        [make_embedded("a", ref="d1"), make_embedded("b", ref="d1", ordinal=1), make_embedded("c", ref="d2")]
    )
    await store.upsert([make_embedded("z", product=PRODUCT_B, ref="d1")])
    doc = ids.document_id(make_embedded("x").chunk.source_id, "d1")
    await store.delete_document(PRODUCT_A, doc)
    assert await store.count(PRODUCT_A) == 1 and await store.count(PRODUCT_B) == 1
    await store.delete_product(PRODUCT_A)
    assert await store.count() == 1 and await store.count(PRODUCT_B) == 1


async def test_delete_document_is_scoped_to_its_product(store: VectorStore) -> None:
    a = make_embedded("same ref", product=PRODUCT_A, ref="same")
    await store.upsert([a])
    # asking to delete product A's document id *as product B* must not touch it
    await store.delete_document(PRODUCT_B, a.chunk.document_id)
    assert await store.count(PRODUCT_A) == 1


async def test_set_acl_changes_visibility_without_touching_vectors(store: VectorStore) -> None:
    c = make_embedded("rotate the staging purge schedule", ref="acl", groups=["ops"])
    await store.upsert([c])
    before = (await dense(store, "rotate the staging purge schedule", flt()))[0]
    await store.set_acl(PRODUCT_A, c.chunk.document_id, ["finance"], 2)
    assert await dense(store, "rotate the staging purge schedule", flt()) == []
    after = (await dense(store, "rotate the staging purge schedule", flt(groups=frozenset({"finance"}))))[0]
    assert after.payload["sensitivity"] == 2 and after.payload["acl_groups"] == ["finance"]
    assert after.score == pytest.approx(before.score, abs=1e-3)  # same vector, no re-embedding


async def test_find_returns_newest_first_and_honours_limit(store: VectorStore) -> None:
    await store.upsert(
        [
            make_embedded(f"item {i}", ref=f"r{i}", updated_at=datetime(2026, 1, 1 + i, tzinfo=UTC))
            for i in range(5)
        ]
    )
    refs = [h.payload["external_ref"] for h in await store.find(flt(), 3)]
    assert refs == ["r4", "r3", "r2"]


async def test_chunks_without_any_keyword_term_are_still_stored(store: VectorStore) -> None:
    c = make_embedded("the of and", ref="stop")
    assert c.sparse_indices == []
    await store.upsert([c])
    assert await store.count() == 1
    assert len(await dense(store, "the of and", flt())) == 1


async def test_scan_yields_every_payload_in_batches(store: VectorStore) -> None:
    await store.upsert([make_embedded(f"scan {i}", ref=f"s{i}") for i in range(7)])
    batches = [b async for b in store.scan(batch=3)]
    assert sum(len(b) for b in batches) == 7 and all(len(b) <= 3 for b in batches)
    assert {p.payload["external_ref"] for b in batches for p in b} == {f"s{i}" for i in range(7)}


async def test_generations_switch_reads_atomically(isolated_store: VectorStore) -> None:
    store = isolated_store
    await seed(store)
    old = store.generation
    new = await store.create_generation(f"{old}-next")
    await new.upsert([make_embedded("completely new generation text", ref="n")])
    assert await store.count() == len(TEXTS)  # reads still on the old generation
    await store.activate_generation(new)
    assert store.generation != old and await store.count() == 1
    (hit,) = await dense(store, "completely new generation text", flt())
    assert hit.payload["external_ref"] == "n"
    with pytest.raises(ValueError):
        await store.drop_generation(store.generation)
    await store.drop_generation(old)


async def test_health_and_ready(store: VectorStore) -> None:
    assert await store.health() is True
    await store.ensure_ready()


def test_memory_store_rejects_duplicate_generation() -> None:
    import asyncio

    async def run() -> None:
        s = MemoryVectorStore()
        await s.create_generation("g2")
        with pytest.raises(ValueError):
            await s.create_generation("g2")

    asyncio.run(run())


async def test_dimension_is_part_of_the_layout() -> None:
    assert DIM == 64


async def test_delete_stale_and_set_acl_never_touch_another_products_document(store: VectorStore) -> None:
    """Both operations name a product and a document. Named with product A and product B's document, they must change
    nothing of B's. (Found by review: removing the product condition from pgvector's statements broke no test.)"""
    mine = make_embedded("alpha page about restarts", ref="same", product=PRODUCT_A)
    theirs = make_embedded("beta page about restarts", ref="same", product=PRODUCT_B)
    await store.upsert([mine, theirs])
    await store.delete_stale(
        PRODUCT_A, theirs.chunk.document_id, "v-newer"
    )  # would supersede B's chunk if unscoped
    await store.set_acl(PRODUCT_A, theirs.chunk.document_id, ["nobody"], 3)
    b_view = flt(product_ids=frozenset({PRODUCT_B}))
    seen = await store.find(b_view, 10)
    assert [h.payload["content"] for h in seen] == ["beta page about restarts"]
    assert seen[0].payload["acl_groups"] == ["ops"] and seen[0].payload["sensitivity"] == 1
