"""Sync worker: claims queued runs from PostgreSQL and executes them.

This is a stand-in for the Temporal worker that will own scheduling (TRD P5, 7.1): the claim is
atomic (`FOR UPDATE SKIP LOCKED`), a heartbeat proves liveness, stale runs go back to the queue,
and the work itself (`sync_source`) is idempotent, so swapping the loop for a Temporal activity
changes no pipeline code.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
import uuid
from collections.abc import Callable

from aegis_kb.config import Settings
from aegis_kb.db.repo import MetadataRepo
from aegis_kb.domain import RunStatus, SyncRun
from aegis_kb.errors import AegisError
from aegis_kb.ingest.pipeline import IngestPipeline
from aegis_kb.ingest.sync import SyncAborted, SyncCancelled, sync_source
from aegis_kb.observability import SYNC_RUNS, trace_context
from aegis_kb.sources import KnowledgeConnector, build_connector

log = logging.getLogger(__name__)

ConnectorFactory = Callable[..., KnowledgeConnector]


class SyncWorker:
    def __init__(
        self,
        settings: Settings,
        repo: MetadataRepo,
        pipeline: IngestPipeline,
        *,
        worker_id: str | None = None,
        connector_factory: ConnectorFactory = build_connector,
    ) -> None:
        self._s = settings
        self._repo = repo
        self._pipeline = pipeline
        self._factory = connector_factory
        self.worker_id = worker_id or f"{socket.gethostname()}-{uuid.uuid4().hex[:6]}"

    async def run_once(self) -> SyncRun | None:
        """Requeue stale runs, claim one run and execute it. Returns the executed run, if any; a run handed
        back because its source was locked counts as none, so an idle loop waits before claiming again."""
        await self._repo.requeue_stale_runs(self._s.worker_stale_after_seconds, max_attempts=3)
        run = await self._repo.claim_run(self.worker_id)
        if run is None:
            return None
        with trace_context():
            executed = await self._execute(run)
        return run if executed else None

    async def run_forever(self, stop: asyncio.Event) -> None:
        log.info("sync worker started", extra={"worker_id": self.worker_id})
        while not stop.is_set():
            try:
                did = await self.run_once()
            except Exception:
                log.exception("worker iteration failed")
                did = None
            if did is None:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=self._s.worker_poll_seconds)
                except TimeoutError:
                    pass
        log.info("sync worker stopped", extra={"worker_id": self.worker_id})

    async def _execute(self, run: SyncRun) -> bool:
        pid = run.product_id
        counters: dict[str, int] = {}
        status, error = RunStatus.SUCCEEDED, None
        lost = False  # a heartbeat found the run cancelled, or reaped and claimed by another worker
        handed_back = False

        async def heartbeat() -> bool:
            nonlocal lost
            if not lost and not await self._repo.heartbeat_run(
                pid, run.run_id, counters, worker_id=self.worker_id
            ):
                lost = True
            return not lost

        async def keep_alive() -> None:
            # The sync beats between batches, but a slow listing or batch would leave the run silent for longer
            # than worker_stale_after_seconds; it would be requeued and claimed by another worker mid-sync.
            while not lost:
                await asyncio.sleep(self._s.worker_heartbeat_seconds)
                try:
                    await heartbeat()
                except (
                    Exception
                ):  # a database blip: the next beat tries again, the run is stale only much later
                    log.warning("sync heartbeat failed", extra={"run_id": str(run.run_id)}, exc_info=True)

        beats = asyncio.create_task(keep_alive())
        try:
            source = await self._repo.get_source(pid, run.source_id)
            if source is None:
                raise AegisError("the source no longer exists")
            if source.paused:
                status, error = RunStatus.CANCELLED, "source is paused"
            else:
                connector = self._factory(source, self._s.fs_allowed_roots)

                async def beat(c: dict[str, int]) -> bool:
                    nonlocal counters
                    counters = c
                    return await heartbeat()

                report = await sync_source(
                    self._pipeline,
                    self._repo,
                    self._s,
                    source,
                    connector,
                    full=run.full_resync,
                    heartbeat=beat,
                    actor=run.requested_by or "sync-worker",
                )
                counters = {**counters, **dict(report.counters)}
                # The source is being synced elsewhere: by a load-pack, or by a worker that lost this very run and
                # has not yet noticed. Cancelling would end the run for good; it goes back to the queue instead.
                handed_back = report.skipped_locked
                if report.failures:
                    error = f"{len(report.failures)} document(s) failed: " + "; ".join(report.failures[:3])
        except SyncCancelled:
            status, error = RunStatus.CANCELLED, "cancelled"
        except SyncAborted as exc:
            status, error = RunStatus.FAILED, str(exc)
        except AegisError as exc:
            status, error = RunStatus.FAILED, exc.detail
        except Exception as exc:
            log.exception("sync run crashed", extra={"run_id": str(run.run_id)})
            status, error = RunStatus.FAILED, f"{type(exc).__name__}"
        finally:
            beats.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await beats
        if handed_back:
            await self._repo.release_run(pid, run.run_id, worker_id=self.worker_id)
            log.info("source is locked; sync run handed back to the queue", extra={"run_id": str(run.run_id)})
            return False
        SYNC_RUNS.labels(status.value).inc()
        # a no-op when the run is no longer ours: its new owner (or the cancel) decides how it ends
        await self._repo.finish_run(pid, run.run_id, status, counters, error, worker_id=self.worker_id)
        log.info(
            "sync run finished",
            extra={"run_id": str(run.run_id), "status": status.value, "counters": counters, "lost": lost},
        )
        return True
