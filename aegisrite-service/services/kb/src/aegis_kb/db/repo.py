"""MetadataRepo: persistence for sources, documents, sync runs and idempotency keys.

Every method that touches product-owned rows takes the product id and scopes to it; the
PostgreSQL implementation also sets ``aegis.product_ids`` per transaction so row-level
security is a second wall behind the application check (TRD 11.2, 16.2).
"""

from __future__ import annotations

import base64
import json
import uuid
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from aegis_kb.domain import DocStatus, DocType, DocumentRecord, IdempotencyRecord, RunStatus, Source, SyncRun


@dataclass
class DocumentPage:
    items: list[DocumentRecord]
    next_cursor: str | None = None


@dataclass
class DocumentQuery:
    source_id: uuid.UUID | None = None
    status: DocStatus | None = None
    doc_type: DocType | None = None
    limit: int = 50
    cursor: str | None = None
    external_ref_prefix: str | None = None


@dataclass
class StatusCounts:
    by_status: dict[str, int] = field(default_factory=dict)


def encode_cursor(updated_at: datetime, document_id: uuid.UUID) -> str:
    raw = json.dumps([updated_at.isoformat(), str(document_id)]).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        ts, did = json.loads(raw)
        return datetime.fromisoformat(ts), uuid.UUID(did)
    except (ValueError, TypeError) as exc:
        raise ValueError("invalid cursor") from exc


class MetadataRepo(Protocol):
    # --- sources ----------------------------------------------------------------------------
    async def create_source(self, source: Source) -> Source: ...

    async def get_source(self, product_id: uuid.UUID, source_id: uuid.UUID) -> Source | None: ...

    async def list_sources(self, product_id: uuid.UUID) -> list[Source]: ...

    async def save_source(self, source: Source, *, expected_updated_at: datetime | None = None) -> bool:
        """Write the settings people edit (name, kind, config, ACL, sensitivity, paused); the sync's own
        bookkeeping (cursor, last_sync_at) is left as it is. With ``expected_updated_at`` it is a
        compare-and-swap: nothing is written, and False returned, when the source changed since that
        version was read. False also when the source is gone."""
        ...

    async def record_sync(
        self, product_id: uuid.UUID, source_id: uuid.UUID, cursor: dict[str, Any] | None
    ) -> None:
        """A finished sync's bookkeeping only (cursor, last_sync_at = now): never the edited settings, which
        may have changed while the sync ran."""
        ...

    async def delete_source(self, product_id: uuid.UUID, source_id: uuid.UUID) -> None: ...

    # --- documents --------------------------------------------------------------------------
    async def get_document(self, product_id: uuid.UUID, document_id: uuid.UUID) -> DocumentRecord | None: ...

    async def documents_by_ref(
        self, product_id: uuid.UUID, source_id: uuid.UUID
    ) -> dict[str, DocumentRecord]:
        """Every non-deleted document of the source, keyed by external_ref."""
        ...

    async def save_document(self, doc: DocumentRecord) -> None: ...

    async def list_documents(self, product_id: uuid.UUID, query: DocumentQuery) -> DocumentPage: ...

    async def status_counts(
        self, product_id: uuid.UUID, source_id: uuid.UUID | None = None
    ) -> StatusCounts: ...

    # --- sync runs --------------------------------------------------------------------------
    async def enqueue_run(self, run: SyncRun) -> tuple[SyncRun, bool]:
        """Returns (run, created). An already queued/running run for the source is returned as is."""
        ...

    async def claim_run(self, worker_id: str) -> SyncRun | None: ...

    async def heartbeat_run(
        self, product_id: uuid.UUID, run_id: uuid.UUID, counters: dict[str, int], *, worker_id: str
    ) -> bool:
        """False when the run is no longer running for this worker (cancelled, reaped, claimed by another
        worker): the worker must stop."""
        ...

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
        """Only while the run is running for this worker; a run another worker now owns is not touched."""
        ...

    async def release_run(self, product_id: uuid.UUID, run_id: uuid.UUID, *, worker_id: str) -> bool:
        """Hand a run this worker claimed back to the queue, as if never claimed (no attempt counted)."""
        ...

    async def cancel_run(self, product_id: uuid.UUID, run_id: uuid.UUID) -> bool: ...

    async def get_run(self, product_id: uuid.UUID, run_id: uuid.UUID) -> SyncRun | None: ...

    async def list_runs(
        self, product_id: uuid.UUID, source_id: uuid.UUID, limit: int = 20
    ) -> list[SyncRun]: ...

    async def requeue_stale_runs(self, older_than_s: float, max_attempts: int) -> int:
        """Running runs with no heartbeat go back to the queue (or fail after max_attempts)."""
        ...

    def source_lock(self, source_id: uuid.UUID) -> AbstractAsyncContextManager[bool]:
        """Exclusive per-source lock; yields False when another worker holds it."""
        ...

    # --- idempotency ------------------------------------------------------------------------
    async def idempotency_get(self, scope: str, key: str) -> IdempotencyRecord | None: ...

    async def idempotency_put(self, record: IdempotencyRecord) -> bool:
        """Insert if absent; False if the (scope, key) already exists."""
        ...

    async def purge_idempotency(self, older_than_s: float) -> int: ...

    async def health(self) -> bool: ...
