from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from aegis_kb.domain import (
    DocFormat,
    DocType,
    DocumentRef,
    RawDocument,
    RunStatus,
    Source,
    SourceKind,
    SyncRun,
)
from aegis_kb.errors import ConnectorError
from aegis_kb.ingest import SyncWorker
from aegis_kb.sources.base import Listing
from tests.unit.conftest import Env

DOC = "# {n}\n\nThe extractor retries a failed table after a short wait ({n})."


class Scripted:
    """A connector whose listing and documents are scripted by the test."""

    def __init__(
        self,
        docs: dict[str, str],
        *,
        on_fetch: Any = None,
        list_error: Exception | None = None,
        list_delay: float = 0.0,
    ) -> None:
        self.docs, self.on_fetch, self.list_error, self.list_delay = docs, on_fetch, list_error, list_delay

    async def list_documents(self, cursor: Any) -> Listing:
        await asyncio.sleep(self.list_delay)
        if self.list_error:
            raise self.list_error
        return Listing(
            refs=[DocumentRef(external_ref=r, revision=str(hash(t))) for r, t in self.docs.items()],
            cursor={"n": len(self.docs)},
        )

    async def fetch(self, ref: DocumentRef) -> RawDocument:
        if self.on_fetch:
            await self.on_fetch(ref)
        return RawDocument(
            external_ref=ref.external_ref,
            content=self.docs[ref.external_ref].encode(),
            format=DocFormat.MARKDOWN,
            doc_type=DocType.RUNBOOK,
            revision=ref.revision,
        )


async def setup(env: Env, connector: Any, **src: Any) -> tuple[SyncWorker, SyncRun]:
    source = env.source.model_copy(update={"kind": SourceKind.FILESYSTEM, **src})
    env.source = source
    await env.repo.create_source(source)
    run, _ = await env.repo.enqueue_run(
        SyncRun(product_id=env.product, source_id=source.source_id, requested_by="alice")
    )
    worker = SyncWorker(
        env.settings, env.repo, env.pipeline, worker_id="w1", connector_factory=lambda s, roots: connector
    )
    return worker, run


async def test_successful_run(env: Env) -> None:
    worker, run = await setup(env, Scripted({f"d{i}.md": DOC.format(n=i) for i in range(3)}))
    claimed = await worker.run_once()
    assert claimed is not None and claimed.run_id == run.run_id
    done = await env.repo.get_run(env.product, run.run_id)
    assert done is not None and done.status is RunStatus.SUCCEEDED and done.error is None
    assert done.counters["indexed"] == 3 and done.finished_at is not None
    assert await worker.run_once() is None  # queue drained


async def test_failed_documents_are_summarised_but_the_run_succeeds(env: Env) -> None:
    worker, run = await setup(env, Scripted({"good.md": DOC.format(n="g"), "bad.md": "   "}))
    await worker.run_once()
    done = await env.repo.get_run(env.product, run.run_id)
    assert done is not None and done.status is RunStatus.SUCCEEDED and done.counters["indexed"] == 1
    assert done.error and "1 document(s) failed" in done.error and "bad.md" in done.error


async def test_paused_missing_and_broken_sources(env: Env) -> None:
    worker, run = await setup(env, Scripted({}), paused=True)
    await worker.run_once()
    r = await env.repo.get_run(env.product, run.run_id)
    assert r is not None and r.status is RunStatus.CANCELLED and r.error == "source is paused"

    # source deleted after the run was queued
    other = Source(product_id=env.product, name="gone", kind=SourceKind.FILESYSTEM)
    await env.repo.create_source(other)
    queued, _ = await env.repo.enqueue_run(SyncRun(product_id=env.product, source_id=other.source_id))
    await env.repo.delete_source(env.product, other.source_id)
    await worker.run_once()
    gone = await env.repo.get_run(env.product, queued.run_id)
    assert gone is not None and gone.status is RunStatus.FAILED and "no longer exists" in (gone.error or "")


async def test_listing_failure_fails_the_run_with_a_readable_reason(env: Env) -> None:
    worker, run = await setup(env, Scripted({}, list_error=ConnectorError("mount is gone")))
    await worker.run_once()
    r = await env.repo.get_run(env.product, run.run_id)
    assert r is not None and r.status is RunStatus.FAILED and "mount is gone" in (r.error or "")


async def test_crashes_are_contained_and_do_not_leak_details(env: Env) -> None:
    worker, run = await setup(env, Scripted({}, list_error=RuntimeError("internal password=hunter2xyz")))
    await worker.run_once()
    r = await env.repo.get_run(env.product, run.run_id)
    assert r is not None and r.status is RunStatus.FAILED and r.error == "RuntimeError"


async def test_embedding_outage_fails_the_run_and_a_new_run_recovers(env: Env) -> None:
    docs = {f"d{i:02d}.md": DOC.format(n=i) for i in range(20)}
    worker, run = await setup(env, Scripted(docs))
    env.embedder.fail = True
    await worker.run_once()
    r = await env.repo.get_run(env.product, run.run_id)
    assert r is not None and r.status is RunStatus.FAILED and "retried" in (r.error or "")
    env.embedder.fail = False
    again, _ = await env.repo.enqueue_run(SyncRun(product_id=env.product, source_id=env.source.source_id))
    await worker.run_once()
    ok = await env.repo.get_run(env.product, again.run_id)
    assert ok is not None and ok.status is RunStatus.SUCCEEDED and await env.store.count() >= 20


async def test_cancelling_a_running_run_stops_the_work(env: Env) -> None:
    docs = {f"d{i:02d}.md": DOC.format(n=i) for i in range(30)}
    holder: dict[str, SyncRun] = {}

    async def cancel_on_first_fetch(ref: DocumentRef) -> None:
        if "run" in holder and ref.external_ref == "d00.md":
            await env.repo.cancel_run(env.product, holder["run"].run_id)

    connector = Scripted(docs, on_fetch=cancel_on_first_fetch)
    worker, run = await setup(env, connector)
    holder["run"] = run
    await worker.run_once()
    r = await env.repo.get_run(env.product, run.run_id)
    assert (
        r is not None and r.status is RunStatus.CANCELLED
    )  # the worker saw the cancel at its next heartbeat and stopped
    assert await env.store.count() < 30 * 2


async def test_stale_runs_from_a_dead_worker_are_picked_up(env: Env) -> None:
    worker, run = await setup(env, Scripted({"a.md": DOC.format(n="a")}))
    stale = await env.repo.claim_run(
        "dead-worker"
    )  # claimed, then the worker died: no heartbeat ever arrives
    assert stale is not None
    env.settings = env.settings.model_copy(update={"worker_stale_after_seconds": 0.0})
    worker = SyncWorker(
        env.settings,
        env.repo,
        env.pipeline,
        worker_id="w2",
        connector_factory=lambda s, r: Scripted({"a.md": DOC.format(n="a")}),
    )
    await asyncio.sleep(0.01)
    claimed = await worker.run_once()
    assert claimed is not None and claimed.run_id == run.run_id
    done = await env.repo.get_run(env.product, run.run_id)
    assert done is not None and done.status is RunStatus.SUCCEEDED and done.attempts == 1


async def test_run_forever_processes_work_and_stops_on_signal(env: Env, tmp_path: Path) -> None:
    worker, run = await setup(env, Scripted({"a.md": DOC.format(n="a")}))
    worker._s = env.settings.model_copy(update={"worker_poll_seconds": 0.01})
    stop = asyncio.Event()
    task = asyncio.create_task(worker.run_forever(stop))
    for _ in range(100):
        r = await env.repo.get_run(env.product, run.run_id)
        if r and r.status is RunStatus.SUCCEEDED:
            break
        await asyncio.sleep(0.02)
    stop.set()
    await asyncio.wait_for(task, timeout=2)
    r = await env.repo.get_run(env.product, run.run_id)
    assert r is not None and r.status is RunStatus.SUCCEEDED


async def test_run_forever_survives_a_failing_iteration(env: Env) -> None:
    worker, _ = await setup(env, Scripted({}))
    calls = 0
    real = worker.run_once

    async def flaky() -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("database blip")
        return await real()

    worker.run_once = flaky  # type: ignore[method-assign]
    worker._s = env.settings.model_copy(update={"worker_poll_seconds": 0.01})
    stop = asyncio.Event()
    task = asyncio.create_task(worker.run_forever(stop))
    await asyncio.sleep(0.15)
    stop.set()
    await asyncio.wait_for(task, timeout=2)
    assert calls >= 2


def test_worker_id_defaults_are_unique(env: Env) -> None:
    a = SyncWorker(env.settings, env.repo, env.pipeline)
    b = SyncWorker(env.settings, env.repo, env.pipeline)
    assert a.worker_id != b.worker_id
    pytest.importorskip("socket")


# --------------------------------------------------------------- review S4-03


def fast(env: Env, **kw: Any) -> Any:
    return env.settings.model_copy(update={"worker_heartbeat_seconds": 0.05, **kw})


async def test_a_sync_slower_than_the_stale_timeout_keeps_its_run(env: Env) -> None:
    """S4-03: the worker beat only between batches of 16, so a slow listing or first batch looked dead after
    worker_stale_after_seconds; a second worker requeued and claimed the run, found the source locked and
    cancelled it, and the first stopped part-way with no cursor saved."""
    docs = {f"d{i:02d}.md": DOC.format(n=i) for i in range(20)}

    async def slow_first_fetch(ref: DocumentRef) -> None:
        if ref.external_ref == "d00.md":
            await asyncio.sleep(0.8)

    connector = Scripted(docs, on_fetch=slow_first_fetch, list_delay=0.8)
    worker, run = await setup(env, connector)
    settings = fast(env, worker_stale_after_seconds=0.5)
    worker._s = settings
    other = SyncWorker(
        settings, env.repo, env.pipeline, worker_id="w2", connector_factory=lambda s, r: connector
    )
    first = asyncio.create_task(worker.run_once())
    stolen = []
    while not first.done():  # a second worker polls all through the slow listing and the slow batch
        await asyncio.sleep(0.1)
        if (claimed := await other.run_once()) is not None:
            stolen.append(claimed)
    assert (await first) is not None and stolen == []
    done = await env.repo.get_run(env.product, run.run_id)
    assert done is not None and done.status is RunStatus.SUCCEEDED and done.worker_id == "w1"
    assert done.counters["indexed"] == 20 and done.attempts == 0
    src = await env.repo.get_source(env.product, env.source.source_id)
    assert src is not None and src.cursor == {"n": 20}


async def test_a_worker_that_finds_the_source_locked_hands_the_run_back(env: Env) -> None:
    """S4-03: a run claimed while the source is locked (a load-pack, or a worker still finishing) was
    cancelled for good."""
    worker, run = await setup(env, Scripted({f"d{i}.md": DOC.format(n=i) for i in range(3)}))
    async with env.repo.source_lock(env.source.source_id) as held:
        assert held
        assert await worker.run_once() is None  # nothing was run
        r = await env.repo.get_run(env.product, run.run_id)
        assert r is not None and r.status is RunStatus.QUEUED and r.worker_id is None
        assert r.attempts == 0 and r.error is None and r.finished_at is None
    claimed = await worker.run_once()
    assert claimed is not None and claimed.run_id == run.run_id
    done = await env.repo.get_run(env.product, run.run_id)
    assert done is not None and done.status is RunStatus.SUCCEEDED and done.counters["indexed"] == 3


async def test_a_run_taken_from_a_worker_is_not_cancelled_by_either_worker(env: Env) -> None:
    """S4-03: once a run is reaped and claimed by a second worker, the first stops at its next heartbeat
    without finishing the run, and the second, finding the first still holds the source lock, hands the run
    back rather than cancelling it. The run then completes."""
    docs = {f"d{i:02d}.md": DOC.format(n=i) for i in range(20)}
    gate = asyncio.Event()

    async def hold_first_fetch(ref: DocumentRef) -> None:
        if ref.external_ref == "d00.md":
            await gate.wait()

    connector = Scripted(docs, on_fetch=hold_first_fetch)
    worker, run = await setup(env, connector)
    first = asyncio.create_task(worker.run_once())
    await asyncio.sleep(0.1)  # w1 is inside its first batch, holding the source lock
    assert await env.repo.requeue_stale_runs(0.05, 3) == 1  # as if w1's heartbeats had stopped for a while
    other = SyncWorker(
        env.settings, env.repo, env.pipeline, worker_id="w2", connector_factory=lambda s, r: connector
    )
    assert await other.run_once() is None  # claimed, found the source locked, handed back
    r = await env.repo.get_run(env.product, run.run_id)
    assert r is not None and r.status is RunStatus.QUEUED
    gate.set()
    await first  # w1 learns the run is no longer its own and stops
    r = await env.repo.get_run(env.product, run.run_id)
    assert r is not None and r.status is RunStatus.QUEUED and r.error is None
    assert await other.run_once() is not None
    done = await env.repo.get_run(env.product, run.run_id)
    assert done is not None and done.status is RunStatus.SUCCEEDED and done.worker_id == "w2"
    assert (await env.repo.status_counts(env.product)).by_status == {"indexed": 20}
    src = await env.repo.get_source(env.product, env.source.source_id)
    assert src is not None and src.cursor == {"n": 20}


def test_the_heartbeat_must_be_more_frequent_than_the_stale_timeout() -> None:
    from aegis_kb.config import Settings

    with pytest.raises(ValueError, match="worker_heartbeat_seconds"):
        Settings(worker_heartbeat_seconds=60, worker_stale_after_seconds=60)
