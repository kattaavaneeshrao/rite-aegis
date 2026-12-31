"""In-memory MetadataRepo: reference semantics for the repo contract (and unit-test double)."""

from __future__ import annotations

import asyncio
import copy
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from aegis_kb.db.repo import (
    DocumentPage,
    DocumentQuery,
    StatusCounts,
    decode_cursor,
    encode_cursor,
)
from aegis_kb.domain import DocStatus, DocumentRecord, IdempotencyRecord, RunStatus, Source, SyncRun
from aegis_kb.errors import Conflict

_ACTIVE = (RunStatus.QUEUED, RunStatus.RUNNING)


class MemoryMetadataRepo:
    def __init__(self, *, clock: Callable[[], datetime] | None = None) -> None:
        self._clock = clock or (lambda: datetime.now(UTC))
        self._sources: dict[uuid.UUID, Source] = {}
        self._docs: dict[uuid.UUID, DocumentRecord] = {}
        self._runs: dict[uuid.UUID, SyncRun] = {}
        self._idem: dict[tuple[str, str], IdempotencyRecord] = {}
        self._locks: dict[uuid.UUID, asyncio.Lock] = {}

    # ---------------------------------------------------------------- sources

    async def create_source(self, source: Source) -> Source:
        for s in self._sources.values():
            if s.product_id == source.product_id and s.name == source.name and s.deleted_at is None:
                raise Conflict(f"a knowledge source named {source.name!r} already exists")
        self._sources[source.source_id] = source.model_copy(deep=True)
        return source

    async def get_source(self, product_id: uuid.UUID, source_id: uuid.UUID) -> Source | None:
        s = self._sources.get(source_id)
        return s.model_copy(deep=True) if s and s.product_id == product_id and s.deleted_at is None else None

    async def list_sources(self, product_id: uuid.UUID) -> list[Source]:
        return sorted(
            (
                s.model_copy(deep=True)
                for s in self._sources.values()
                if s.product_id == product_id and s.deleted_at is None
            ),
            key=lambda s: (s.created_at, s.name),
        )

    def _live_source(self, product_id: uuid.UUID, source_id: uuid.UUID) -> Source | None:
        s = self._sources.get(source_id)
        return s if s and s.product_id == product_id and s.deleted_at is None else None

    def _next_version(self, cur: Source) -> datetime:
        # updated_at is the ETag: it must move on every write, even two in the same clock tick
        return max(self._clock(), cur.updated_at + timedelta(microseconds=1))

    async def save_source(self, source: Source, *, expected_updated_at: datetime | None = None) -> bool:
        cur = self._live_source(source.product_id, source.source_id)
        if cur is None or (expected_updated_at is not None and cur.updated_at != expected_updated_at):
            return False
        for s in self._sources.values():
            if (
                s.source_id != source.source_id
                and s.product_id == source.product_id
                and s.name == source.name
                and s.deleted_at is None
            ):
                raise Conflict(f"a knowledge source named {source.name!r} already exists")
        edited = source.model_dump(
            include={"name", "kind", "config", "default_acl_groups", "sensitivity", "paused"}
        )
        self._sources[source.source_id] = cur.model_copy(
            update={**edited, "updated_at": self._next_version(cur)}, deep=True
        )
        return True

    async def record_sync(
        self, product_id: uuid.UUID, source_id: uuid.UUID, cursor: dict[str, Any] | None
    ) -> None:
        cur = self._live_source(product_id, source_id)
        if cur is not None:
            self._sources[source_id] = cur.model_copy(
                update={
                    "cursor": copy.deepcopy(cursor),
                    "last_sync_at": self._clock(),
                    "updated_at": self._next_version(cur),
                }
            )

    async def delete_source(self, product_id: uuid.UUID, source_id: uuid.UUID) -> None:
        s = self._sources.get(source_id)
        if s and s.product_id == product_id:
            self._sources[source_id] = s.model_copy(update={"deleted_at": self._clock()})

    # ---------------------------------------------------------------- documents

    async def get_document(self, product_id: uuid.UUID, document_id: uuid.UUID) -> DocumentRecord | None:
        d = self._docs.get(document_id)
        return d.model_copy(deep=True) if d and d.product_id == product_id else None

    async def documents_by_ref(
        self, product_id: uuid.UUID, source_id: uuid.UUID
    ) -> dict[str, DocumentRecord]:
        return {
            d.external_ref: d.model_copy(deep=True)
            for d in self._docs.values()
            if d.product_id == product_id and d.source_id == source_id and d.status is not DocStatus.DELETED
        }

    async def save_document(self, doc: DocumentRecord) -> None:
        self._docs[doc.document_id] = doc.model_copy(update={"updated_at": self._clock()}, deep=True)

    async def list_documents(self, product_id: uuid.UUID, query: DocumentQuery) -> DocumentPage:
        rows = [
            d
            for d in self._docs.values()
            if d.product_id == product_id
            and (query.source_id is None or d.source_id == query.source_id)
            and (query.status is None or d.status is query.status)
            and (query.status is not None or d.status is not DocStatus.DELETED)
            and (query.doc_type is None or d.doc_type is query.doc_type)
            and (not query.external_ref_prefix or d.external_ref.startswith(query.external_ref_prefix))
        ]
        rows.sort(key=lambda d: (d.updated_at, str(d.document_id)), reverse=True)
        if query.cursor:
            ts, did = decode_cursor(query.cursor)
            rows = [d for d in rows if (d.updated_at, str(d.document_id)) < (ts, str(did))]
        page = rows[: query.limit]
        more = len(rows) > query.limit
        nxt = encode_cursor(page[-1].updated_at, page[-1].document_id) if more and page else None
        return DocumentPage([d.model_copy(deep=True) for d in page], nxt)

    async def status_counts(self, product_id: uuid.UUID, source_id: uuid.UUID | None = None) -> StatusCounts:
        counts: dict[str, int] = {}
        for d in self._docs.values():
            if d.product_id == product_id and (source_id is None or d.source_id == source_id):
                counts[d.status.value] = counts.get(d.status.value, 0) + 1
        return StatusCounts(counts)

    # ---------------------------------------------------------------- runs

    async def enqueue_run(self, run: SyncRun) -> tuple[SyncRun, bool]:
        for r in self._runs.values():
            if r.source_id == run.source_id and r.status in _ACTIVE:
                return r.model_copy(deep=True), False
        self._runs[run.run_id] = run.model_copy(deep=True)
        return run, True

    async def claim_run(self, worker_id: str) -> SyncRun | None:
        queued = sorted(
            (r for r in self._runs.values() if r.status is RunStatus.QUEUED), key=lambda r: r.created_at
        )
        if not queued:
            return None
        now = self._clock()
        claimed = queued[0].model_copy(
            update={
                "status": RunStatus.RUNNING,
                "worker_id": worker_id,
                "started_at": now,
                "heartbeat_at": now,
            }
        )
        self._runs[claimed.run_id] = claimed
        return claimed.model_copy(deep=True)

    def _owned_run(self, product_id: uuid.UUID, run_id: uuid.UUID, worker_id: str) -> SyncRun | None:
        r = self._runs.get(run_id)
        ok = r and r.product_id == product_id and r.status is RunStatus.RUNNING and r.worker_id == worker_id
        return r if ok else None

    async def heartbeat_run(
        self, product_id: uuid.UUID, run_id: uuid.UUID, counters: dict[str, int], *, worker_id: str
    ) -> bool:
        r = self._owned_run(product_id, run_id, worker_id)
        if r is None:
            return False
        self._runs[run_id] = r.model_copy(update={"heartbeat_at": self._clock(), "counters": dict(counters)})
        return True

    async def finish_run(
        self,
        product_id: uuid.UUID,
        run_id: uuid.UUID,
        status: RunStatus,
        counters: dict[str, int],
        error: str | None,
        *,
        worker_id: str,
    ) -> None:
        r = self._owned_run(product_id, run_id, worker_id)
        if r is None:
            return
        self._runs[run_id] = r.model_copy(
            update={
                "status": status,
                "counters": dict(counters),
                "error": error,
                "finished_at": self._clock(),
            }
        )

    async def release_run(self, product_id: uuid.UUID, run_id: uuid.UUID, *, worker_id: str) -> bool:
        r = self._owned_run(product_id, run_id, worker_id)
        if r is None:
            return False
        self._runs[run_id] = r.model_copy(
            update={"status": RunStatus.QUEUED, "worker_id": None, "started_at": None, "heartbeat_at": None}
        )
        return True

    async def cancel_run(self, product_id: uuid.UUID, run_id: uuid.UUID) -> bool:
        r = self._runs.get(run_id)
        if r is None or r.product_id != product_id or r.status not in _ACTIVE:
            return False
        self._runs[run_id] = r.model_copy(
            update={"status": RunStatus.CANCELLED, "finished_at": self._clock()}
        )
        return True

    async def get_run(self, product_id: uuid.UUID, run_id: uuid.UUID) -> SyncRun | None:
        r = self._runs.get(run_id)
        return r.model_copy(deep=True) if r and r.product_id == product_id else None

    async def list_runs(self, product_id: uuid.UUID, source_id: uuid.UUID, limit: int = 20) -> list[SyncRun]:
        rows = [r for r in self._runs.values() if r.product_id == product_id and r.source_id == source_id]
        rows.sort(key=lambda r: (r.created_at, r.run_id), reverse=True)  # UUIDv7 ids break timestamp ties
        return [r.model_copy(deep=True) for r in rows[:limit]]

    async def requeue_stale_runs(self, older_than_s: float, max_attempts: int) -> int:
        cutoff = self._clock() - timedelta(seconds=older_than_s)
        n = 0
        for rid, r in list(self._runs.items()):
            if r.status is RunStatus.RUNNING and (r.heartbeat_at or r.started_at or r.created_at) < cutoff:
                attempts = r.attempts + 1
                if attempts >= max_attempts:
                    self._runs[rid] = r.model_copy(
                        update={
                            "status": RunStatus.FAILED,
                            "attempts": attempts,
                            "error": "worker lost",
                            "finished_at": self._clock(),
                        }
                    )
                else:
                    self._runs[rid] = r.model_copy(
                        update={"status": RunStatus.QUEUED, "attempts": attempts, "worker_id": None}
                    )
                n += 1
        return n

    @asynccontextmanager
    async def source_lock(self, source_id: uuid.UUID) -> AsyncIterator[bool]:
        lock = self._locks.setdefault(source_id, asyncio.Lock())
        if lock.locked():
            yield False
            return
        async with lock:
            yield True

    # ---------------------------------------------------------------- idempotency

    async def idempotency_get(self, scope: str, key: str) -> IdempotencyRecord | None:
        r = self._idem.get((scope, key))
        return r.model_copy(deep=True) if r else None

    async def idempotency_put(self, record: IdempotencyRecord) -> bool:
        k = (record.scope, record.key)
        if k in self._idem:
            return False
        self._idem[k] = record.model_copy(deep=True)
        return True

    async def purge_idempotency(self, older_than_s: float) -> int:
        cutoff = self._clock() - timedelta(seconds=older_than_s)
        old = [k for k, r in self._idem.items() if r.created_at < cutoff]
        for k in old:
            del self._idem[k]
        return len(old)

    async def health(self) -> bool:
        return True
