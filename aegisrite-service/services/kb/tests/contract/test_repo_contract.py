"""MetadataRepo contract: the in-memory reference and PostgreSQL (as the non-owner app role) must
behave identically."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from aegis_kb.db.repo import DocumentQuery
from aegis_kb.domain import (
    DocStatus,
    DocType,
    DocumentRecord,
    IdempotencyRecord,
    RunStatus,
    Source,
    SourceKind,
    SyncRun,
)
from aegis_kb.errors import Conflict


def new_source(product: uuid.UUID, name: str = "runbooks", **kw: Any) -> Source:
    return Source(
        product_id=product,
        name=name,
        kind=SourceKind.FILESYSTEM,
        config={"root": "/data"},
        default_acl_groups=["ops"],
        **kw,
    )


def new_doc(src: Source, ref: str, **kw: Any) -> DocumentRecord:
    from aegis_kb import ids

    return DocumentRecord(
        document_id=ids.document_id(src.source_id, ref),
        product_id=src.product_id,
        source_id=src.source_id,
        external_ref=ref,
        doc_type=kw.pop("doc_type", DocType.RUNBOOK),
        acl_groups=["ops"],
        **kw,
    )


@pytest.fixture
def product() -> uuid.UUID:
    return uuid.uuid4()


# ------------------------------------------------------------------------------ sources


async def test_source_crud_and_unique_names(repo: Any, product: uuid.UUID) -> None:
    s = await repo.create_source(new_source(product))
    got = await repo.get_source(product, s.source_id)
    assert (
        got is not None
        and got.name == "runbooks"
        and got.config == {"root": "/data"}
        and got.default_acl_groups == ["ops"]
    )
    with pytest.raises(Conflict):
        await repo.create_source(new_source(product))
    other = await repo.create_source(new_source(product, "manuals"))
    assert {x.name for x in await repo.list_sources(product)} == {"runbooks", "manuals"}

    got.paused = True
    got.config = {"root": "/other"}
    assert await repo.save_source(got) is True
    await repo.record_sync(product, s.source_id, {"mtime": 5})
    again = await repo.get_source(product, s.source_id)
    assert (
        again is not None
        and again.paused
        and again.cursor == {"mtime": 5}
        and again.last_sync_at is not None
        and again.config == {"root": "/other"}
    )
    again.name = "manuals"
    with pytest.raises(Conflict):
        await repo.save_source(again)

    await repo.delete_source(product, other.source_id)
    assert await repo.get_source(product, other.source_id) is None
    await repo.create_source(new_source(product, "manuals"))  # a deleted name can be reused


async def test_sources_are_invisible_across_products(repo: Any) -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    s = await repo.create_source(new_source(a))
    assert await repo.get_source(b, s.source_id) is None
    assert await repo.list_sources(b) == []
    await repo.delete_source(b, s.source_id)  # no effect
    assert await repo.get_source(a, s.source_id) is not None
    hijack = s.model_copy(update={"product_id": b, "name": "hijacked"})
    assert await repo.save_source(hijack) is False  # must not change product a's row
    await repo.record_sync(b, s.source_id, {"commit": "x"})
    kept = await repo.get_source(a, s.source_id)
    assert kept is not None and kept.name == "runbooks" and kept.cursor is None


async def test_a_sync_records_only_its_bookkeeping(repo: Any, product: uuid.UUID) -> None:
    """S4-04: the end of a sync used to write back the whole source as read when the run started,
    reverting edits made while it ran."""
    s = await repo.create_source(new_source(product))
    edited = await repo.get_source(product, s.source_id)
    edited.paused, edited.default_acl_groups, edited.sensitivity = True, ["sre"], 3
    assert await repo.save_source(edited) is True
    before = await repo.get_source(product, s.source_id)
    await repo.record_sync(product, s.source_id, {"commit": "abc"})
    got = await repo.get_source(product, s.source_id)
    assert got.paused and got.default_acl_groups == ["sre"] and got.sensitivity == 3
    assert got.cursor == {"commit": "abc"} and got.last_sync_at is not None
    assert got.updated_at > before.updated_at  # the ETag moves on, as after any write
    renamed = got.model_copy(update={"cursor": None, "name": "renamed"})
    assert await repo.save_source(renamed) is True
    assert (await repo.get_source(product, s.source_id)).cursor == {
        "commit": "abc"
    }  # an edit leaves it alone


async def test_save_source_is_a_compare_and_swap_on_the_version_read(repo: Any, product: uuid.UUID) -> None:
    """S4-04: two edits sent with the same ETag could both pass the If-Match check and both be saved."""
    s = await repo.create_source(new_source(product))
    first = await repo.get_source(product, s.source_id)
    second = await repo.get_source(product, s.source_id)
    version = first.updated_at
    first.paused = True
    second.default_acl_groups = ["sre"]
    assert await repo.save_source(first, expected_updated_at=version) is True
    assert await repo.save_source(second, expected_updated_at=version) is False
    got = await repo.get_source(product, s.source_id)
    assert got.paused and got.default_acl_groups == ["ops"] and got.updated_at != version
    assert await repo.save_source(second, expected_updated_at=got.updated_at) is True
    await repo.delete_source(product, s.source_id)
    assert await repo.save_source(second) is False  # a deleted source is not revived


# ------------------------------------------------------------------------------ documents


async def test_document_upsert_get_and_by_ref(repo: Any, product: uuid.UUID) -> None:
    s = await repo.create_source(new_source(product))
    d = new_doc(
        s,
        "a.md",
        title="A",
        content_sha="ab" * 32,
        status=DocStatus.INDEXED,
        chunk_count=3,
        metadata={"k": [1, 2]},
        sensitivity=2,
        embed_version=1,
        embed_model="m",
    )
    await repo.save_document(d)
    got = await repo.get_document(product, d.document_id)
    assert got is not None
    assert (got.title, got.content_sha, got.chunk_count, got.metadata, got.sensitivity) == (
        "A",
        "ab" * 32,
        3,
        {"k": [1, 2]},
        2,
    )
    got.status, got.chunk_count, got.last_error = DocStatus.FAILED, 0, "boom"
    await repo.save_document(got)  # upsert
    again = (await repo.documents_by_ref(product, s.source_id))["a.md"]
    assert again.status is DocStatus.FAILED and again.last_error == "boom"
    await repo.save_document(again.model_copy(update={"status": DocStatus.DELETED}))
    assert await repo.documents_by_ref(product, s.source_id) == {}  # tombstones are not listed
    assert (await repo.get_document(product, d.document_id)).status is DocStatus.DELETED  # type: ignore[union-attr]


async def test_documents_are_invisible_across_products(repo: Any) -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    s = await repo.create_source(new_source(a))
    d = new_doc(s, "x.md")
    await repo.save_document(d)
    assert await repo.get_document(b, d.document_id) is None
    assert await repo.documents_by_ref(b, s.source_id) == {}
    assert (await repo.list_documents(b, DocumentQuery())).items == []
    assert (await repo.status_counts(b)).by_status == {}


async def test_listing_filters_and_keyset_pagination(repo: Any, product: uuid.UUID) -> None:
    s = await repo.create_source(new_source(product))
    for i in range(7):
        await repo.save_document(
            new_doc(s, f"docs/f{i}.md", doc_type=DocType.RUNBOOK if i % 2 == 0 else DocType.MANUAL)
        )
        await asyncio.sleep(0.002)  # distinct updated_at
    await repo.save_document(new_doc(s, "bad.md", status=DocStatus.QUARANTINED, quarantine_reason="secrets"))
    seen: list[str] = []
    cursor = None
    while True:
        page = await repo.list_documents(product, DocumentQuery(limit=3, cursor=cursor))
        seen.extend(d.external_ref for d in page.items)
        cursor = page.next_cursor
        if not cursor:
            break
    assert len(seen) == 8 and len(set(seen)) == 8
    assert seen[0] == "bad.md"  # newest first
    assert {
        d.external_ref
        for d in (await repo.list_documents(product, DocumentQuery(status=DocStatus.QUARANTINED))).items
    } == {"bad.md"}
    assert len((await repo.list_documents(product, DocumentQuery(doc_type=DocType.MANUAL))).items) == 3
    assert len((await repo.list_documents(product, DocumentQuery(external_ref_prefix="docs/f"))).items) == 7
    assert (
        len((await repo.list_documents(product, DocumentQuery(external_ref_prefix="docs_f"))).items) == 0
    )  # '_' is literal, not a wildcard
    counts = (await repo.status_counts(product, s.source_id)).by_status
    assert counts == {"indexed": 7, "quarantined": 1}
    with pytest.raises(ValueError):
        await repo.list_documents(product, DocumentQuery(cursor="not-a-cursor"))


# ------------------------------------------------------------------------------ runs


async def test_run_lifecycle_and_coalescing(repo: Any, product: uuid.UUID) -> None:
    s = await repo.create_source(new_source(product))
    run, created = await repo.enqueue_run(
        SyncRun(product_id=product, source_id=s.source_id, trigger="api", requested_by="alice")
    )
    assert created and run.status is RunStatus.QUEUED
    again, created2 = await repo.enqueue_run(
        SyncRun(product_id=product, source_id=s.source_id, trigger="webhook")
    )
    assert not created2 and again.run_id == run.run_id  # a queued run absorbs further requests

    claimed = await repo.claim_run("w1")
    assert (
        claimed is not None
        and claimed.run_id == run.run_id
        and claimed.status is RunStatus.RUNNING
        and claimed.worker_id == "w1"
    )
    _, created3 = await repo.enqueue_run(SyncRun(product_id=product, source_id=s.source_id))
    assert not created3  # still active while running
    assert await repo.claim_run("w2") is None
    assert await repo.heartbeat_run(product, run.run_id, {"indexed": 4}, worker_id="w1") is True
    assert (await repo.get_run(product, run.run_id)).counters == {"indexed": 4}  # type: ignore[union-attr]

    await repo.finish_run(product, run.run_id, RunStatus.SUCCEEDED, {"indexed": 9}, None, worker_id="w1")
    done = await repo.get_run(product, run.run_id)
    assert done.status is RunStatus.SUCCEEDED and done.counters == {"indexed": 9} and done.finished_at  # type: ignore[union-attr]
    # finished runs cannot be revived
    assert await repo.heartbeat_run(product, run.run_id, {}, worker_id="w1") is False
    nxt, created4 = await repo.enqueue_run(SyncRun(product_id=product, source_id=s.source_id))
    assert created4 and nxt.run_id != run.run_id
    assert [r.run_id for r in await repo.list_runs(product, s.source_id)][0] == nxt.run_id


async def test_cancel_run_stops_heartbeats(repo: Any, product: uuid.UUID) -> None:
    s = await repo.create_source(new_source(product))
    run, _ = await repo.enqueue_run(SyncRun(product_id=product, source_id=s.source_id))
    await repo.claim_run("w")
    assert await repo.cancel_run(product, run.run_id) is True
    assert await repo.heartbeat_run(product, run.run_id, {}, worker_id="w") is False  # the worker must stop
    assert await repo.cancel_run(product, run.run_id) is False
    assert (await repo.get_run(product, run.run_id)).status is RunStatus.CANCELLED  # type: ignore[union-attr]


async def test_runs_are_invisible_across_products(repo: Any) -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    s = await repo.create_source(new_source(a))
    run, _ = await repo.enqueue_run(SyncRun(product_id=a, source_id=s.source_id))
    assert await repo.get_run(b, run.run_id) is None
    assert await repo.list_runs(b, s.source_id) == []
    assert await repo.cancel_run(b, run.run_id) is False
    await repo.claim_run("w")
    assert await repo.heartbeat_run(b, run.run_id, {}, worker_id="w") is False
    assert await repo.release_run(b, run.run_id, worker_id="w") is False
    await repo.finish_run(b, run.run_id, RunStatus.FAILED, {}, "x", worker_id="w")
    assert (await repo.get_run(a, run.run_id)).status is RunStatus.RUNNING  # type: ignore[union-attr]


async def test_stale_running_runs_are_requeued_then_failed(repo: Any, product: uuid.UUID) -> None:
    s = await repo.create_source(new_source(product))
    run, _ = await repo.enqueue_run(SyncRun(product_id=product, source_id=s.source_id))
    await repo.claim_run("dead-worker")
    assert await repo.requeue_stale_runs(3600, 3) == 0  # heartbeat is fresh
    await asyncio.sleep(0.05)
    assert await repo.requeue_stale_runs(0.01, 3) >= 1
    r = await repo.get_run(product, run.run_id)
    assert r.status is RunStatus.QUEUED and r.attempts == 1 and r.worker_id is None
    for _ in range(2):
        await repo.claim_run("dead-worker")
        await asyncio.sleep(0.05)
        await repo.requeue_stale_runs(0.01, 3)
    r = await repo.get_run(product, run.run_id)
    assert r.status is RunStatus.FAILED and r.error == "worker lost" and r.attempts == 3


async def test_only_the_worker_that_holds_a_run_can_touch_it(repo: Any, product: uuid.UUID) -> None:
    """S4-03: a worker whose run was reaped and claimed by another kept heartbeating and finishing it."""
    s = await repo.create_source(new_source(product))
    run, _ = await repo.enqueue_run(SyncRun(product_id=product, source_id=s.source_id))
    await repo.claim_run("w1")
    await asyncio.sleep(0.05)
    assert await repo.requeue_stale_runs(0.01, 3) == 1  # w1 looked dead
    assert await repo.heartbeat_run(product, run.run_id, {}, worker_id="w1") is False  # queued, not w1's
    assert (await repo.claim_run("w2")).run_id == run.run_id  # type: ignore[union-attr]
    assert await repo.heartbeat_run(product, run.run_id, {"indexed": 1}, worker_id="w1") is False
    await repo.finish_run(product, run.run_id, RunStatus.CANCELLED, {}, "late", worker_id="w1")
    assert await repo.release_run(product, run.run_id, worker_id="w1") is False
    r = await repo.get_run(product, run.run_id)
    assert r.status is RunStatus.RUNNING and r.worker_id == "w2" and r.error is None  # w2's run is untouched
    assert await repo.heartbeat_run(product, run.run_id, {"indexed": 2}, worker_id="w2") is True

    assert await repo.release_run(product, run.run_id, worker_id="w2") is True  # back as if never claimed
    r = await repo.get_run(product, run.run_id)
    assert r.status is RunStatus.QUEUED and r.worker_id is None and r.attempts == 1 and r.finished_at is None
    assert (await repo.claim_run("w3")).run_id == run.run_id  # type: ignore[union-attr]
    await repo.finish_run(product, run.run_id, RunStatus.SUCCEEDED, {"indexed": 3}, None, worker_id="w3")
    assert (await repo.get_run(product, run.run_id)).status is RunStatus.SUCCEEDED  # type: ignore[union-attr]


async def test_source_lock_is_exclusive(repo: Any, product: uuid.UUID) -> None:
    sid = uuid.uuid4()
    async with repo.source_lock(sid) as first:
        assert first is True
        async with repo.source_lock(sid) as second:
            assert second is False
    async with repo.source_lock(sid) as again:
        assert again is True  # released


# ------------------------------------------------------------------------------ idempotency


async def test_idempotency_records(repo: Any) -> None:
    scope = f"u:{uuid.uuid4()}"
    rec = IdempotencyRecord(
        scope=scope, key="k1", request_sha="abc", status_code=202, response={"run_id": "x"}
    )
    assert await repo.idempotency_get(scope, "k1") is None
    assert await repo.idempotency_put(rec) is True
    assert (
        await repo.idempotency_put(rec.model_copy(update={"request_sha": "other"})) is False
    )  # first writer wins
    got = await repo.idempotency_get(scope, "k1")
    assert got is not None and got.request_sha == "abc" and got.response == {"run_id": "x"}
    assert await repo.idempotency_get(scope, "k2") is None
    await asyncio.sleep(0.05)
    assert await repo.purge_idempotency(0.01) >= 1
    assert await repo.idempotency_get(scope, "k1") is None
    assert await repo.health() is True
