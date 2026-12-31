"""PostgreSQL MetadataRepo (SQLAlchemy 2 Core, asyncpg).

Row-level security: every transaction on product-owned tables first sets ``aegis.product_ids``
(transaction-local) to the one product it works for, so even a bug in this module cannot read
another product's rows. The only cross-product operations are two SECURITY DEFINER functions,
``claim_sync_run`` and ``requeue_stale_sync_runs`` (in the metadata schema), which workers need to find work.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from aegis_kb.config import Settings
from aegis_kb.db import tables as t
from aegis_kb.db.repo import DocumentPage, DocumentQuery, StatusCounts, decode_cursor, encode_cursor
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
from aegis_kb.embedding.base import pack_f16, unpack_f16
from aegis_kb.errors import Conflict, DependencyUnavailable


def make_engine(settings: Settings, *, url: str | None = None) -> AsyncEngine:
    return create_async_engine(
        url or settings.database_url,
        pool_size=settings.db_pool_size,
        max_overflow=2,
        pool_pre_ping=True,
        connect_args={"server_settings": {"application_name": "aegis-kb"}},
    )


def _sha_bytes(sha: str | None) -> bytes | None:
    return bytes.fromhex(sha) if sha else None


def _now() -> datetime:
    return datetime.now(UTC)


def _queue_function(name: str, *args: Any) -> sa.Function[Any]:
    """A call of one of the queue's functions in the metadata schema, its arguments sent as bound values."""
    return sa.Function(name, *args, packagenames=(t.SCHEMA,))


class PgMetadataRepo:
    def __init__(self, engine: AsyncEngine, *, statement_timeout_ms: int = 5_000) -> None:
        self._engine = engine
        self._timeout = statement_timeout_ms

    async def aclose(self) -> None:
        await self._engine.dispose()

    @asynccontextmanager
    async def _tx(self, product_id: uuid.UUID | None) -> AsyncIterator[AsyncConnection]:
        try:
            async with self._engine.begin() as conn:
                await conn.execute(
                    sa.text(
                        "SELECT set_config('aegis.product_ids', :p, true), set_config('statement_timeout', :t, true)"
                    ),
                    {"p": "{" + str(product_id) + "}" if product_id else "", "t": str(self._timeout)},
                )
                yield conn
        except (sa.exc.OperationalError, sa.exc.InterfaceError, OSError) as exc:
            raise DependencyUnavailable(f"database unavailable: {type(exc).__name__}") from exc

    # ------------------------------------------------------------------ sources

    @staticmethod
    def _source(row: Any) -> Source:
        return Source(
            source_id=row.source_id,
            product_id=row.product_id,
            name=row.name,
            kind=SourceKind(row.kind),
            config=row.config or {},
            default_acl_groups=list(row.default_acl_groups or []),
            sensitivity=row.sensitivity,
            paused=row.status == "paused",
            cursor=row.cursor,
            last_sync_at=row.last_sync_at,
            created_at=row.created_at,
            updated_at=row.updated_at,
            deleted_at=row.deleted_at,
        )

    @staticmethod
    def _source_values(s: Source) -> dict[str, Any]:
        """The settings people edit; cursor and last_sync_at belong to the sync (record_sync)."""
        return {
            "name": s.name,
            "kind": s.kind.value,
            "config": s.config,
            "default_acl_groups": s.default_acl_groups,
            "sensitivity": s.sensitivity,
            "status": "paused" if s.paused else "active",
        }

    @staticmethod
    def _next_version() -> Any:
        # updated_at is the ETag: it must move on every write, even when now() (the transaction's start) is
        # not later than the version an overlapping transaction just committed
        return sa.func.greatest(sa.func.now(), t.kb_source.c.updated_at + timedelta(microseconds=1))

    async def create_source(self, source: Source) -> Source:
        values = {
            "source_id": source.source_id,
            "product_id": source.product_id,
            **self._source_values(source),
            "cursor": source.cursor,
            "last_sync_at": source.last_sync_at,
        }
        try:
            async with self._tx(source.product_id) as c:
                await c.execute(sa.insert(t.kb_source).values(**values))
        except IntegrityError as exc:
            raise Conflict(f"a knowledge source named {source.name!r} already exists") from exc
        return source

    async def get_source(self, product_id: uuid.UUID, source_id: uuid.UUID) -> Source | None:
        async with self._tx(product_id) as c:
            row = (
                await c.execute(
                    sa.select(t.kb_source).where(
                        t.kb_source.c.source_id == source_id, t.kb_source.c.deleted_at.is_(None)
                    )
                )
            ).first()
        return self._source(row) if row else None

    async def list_sources(self, product_id: uuid.UUID) -> list[Source]:
        async with self._tx(product_id) as c:
            rows = (
                await c.execute(
                    sa.select(t.kb_source)
                    .where(t.kb_source.c.deleted_at.is_(None))
                    .order_by(t.kb_source.c.created_at, t.kb_source.c.name)
                )
            ).all()
        return [self._source(r) for r in rows]

    async def save_source(self, source: Source, *, expected_updated_at: datetime | None = None) -> bool:
        s = t.kb_source.c
        stmt = sa.update(t.kb_source).where(s.source_id == source.source_id, s.deleted_at.is_(None))
        if expected_updated_at is not None:
            # compare-and-swap: an UPDATE that waited on a concurrent writer's row lock re-checks this on the new row
            stmt = stmt.where(s.updated_at == expected_updated_at)
        try:
            async with self._tx(source.product_id) as c:
                res = await c.execute(
                    stmt.values(**self._source_values(source), updated_at=self._next_version())
                )
        except IntegrityError as exc:
            raise Conflict(f"a knowledge source named {source.name!r} already exists") from exc
        return res.rowcount == 1

    async def record_sync(
        self, product_id: uuid.UUID, source_id: uuid.UUID, cursor: dict[str, Any] | None
    ) -> None:
        s = t.kb_source.c
        async with self._tx(product_id) as c:
            await c.execute(
                sa.update(t.kb_source)
                .where(s.source_id == source_id, s.deleted_at.is_(None))
                .values(cursor=cursor, last_sync_at=sa.func.now(), updated_at=self._next_version())
            )

    async def delete_source(self, product_id: uuid.UUID, source_id: uuid.UUID) -> None:
        async with self._tx(product_id) as c:
            await c.execute(
                sa.update(t.kb_source)
                .where(t.kb_source.c.source_id == source_id)
                .values(deleted_at=sa.func.now(), updated_at=sa.func.now())
            )

    # ------------------------------------------------------------------ documents

    @staticmethod
    def _doc(row: Any) -> DocumentRecord:
        return DocumentRecord(
            document_id=row.document_id,
            product_id=row.product_id,
            source_id=row.source_id,
            external_ref=row.external_ref,
            doc_type=DocType(row.doc_type),
            title=row.title,
            url=row.url,
            content_sha=row.content_sha.hex() if row.content_sha else None,
            source_revision=row.source_revision,
            version=row.version,
            acl_groups=list(row.acl_groups or []),
            sensitivity=row.sensitivity,
            status=DocStatus(row.status),
            quarantine_reason=row.quarantine_reason,
            pipeline_fingerprint=row.pipeline_fingerprint,
            chunk_count=row.chunk_count,
            embed_model=row.embed_model,
            embed_version=row.embed_version,
            redaction_version=row.redaction_version,
            attempts=row.attempts,
            last_error=row.last_error,
            metadata=row.metadata or {},
            indexed_at=row.indexed_at,
            updated_at=row.updated_at,
            deleted_at=row.deleted_at,
        )

    async def get_document(self, product_id: uuid.UUID, document_id: uuid.UUID) -> DocumentRecord | None:
        async with self._tx(product_id) as c:
            row = (
                await c.execute(sa.select(t.kb_document).where(t.kb_document.c.document_id == document_id))
            ).first()
        return self._doc(row) if row else None

    async def documents_by_ref(
        self, product_id: uuid.UUID, source_id: uuid.UUID
    ) -> dict[str, DocumentRecord]:
        async with self._tx(product_id) as c:
            rows = (
                await c.execute(
                    sa.select(t.kb_document).where(
                        t.kb_document.c.source_id == source_id,
                        t.kb_document.c.status != DocStatus.DELETED.value,
                    )
                )
            ).all()
        return {r.external_ref: self._doc(r) for r in rows}

    async def save_document(self, doc: DocumentRecord) -> None:
        values: dict[str, Any] = {
            "product_id": doc.product_id,
            "source_id": doc.source_id,
            "external_ref": doc.external_ref,
            "doc_type": doc.doc_type.value,
            "title": doc.title,
            "url": doc.url,
            "content_sha": _sha_bytes(doc.content_sha),
            "source_revision": doc.source_revision,
            "version": doc.version,
            "acl_groups": doc.acl_groups,
            "sensitivity": doc.sensitivity,
            "status": doc.status.value,
            "quarantine_reason": doc.quarantine_reason,
            "pipeline_fingerprint": doc.pipeline_fingerprint,
            "chunk_count": doc.chunk_count,
            "embed_model": doc.embed_model,
            "embed_version": doc.embed_version,
            "redaction_version": doc.redaction_version,
            "attempts": doc.attempts,
            "last_error": doc.last_error,
            "metadata": doc.metadata,
            "indexed_at": doc.indexed_at,
            "deleted_at": doc.deleted_at,
        }
        stmt = pg.insert(t.kb_document).values(document_id=doc.document_id, **values)
        stmt = stmt.on_conflict_do_update(
            index_elements=[t.kb_document.c.document_id], set_={**values, "updated_at": sa.func.now()}
        )
        async with self._tx(doc.product_id) as c:
            await c.execute(stmt)

    async def list_documents(self, product_id: uuid.UUID, query: DocumentQuery) -> DocumentPage:
        d = t.kb_document.c
        stmt = sa.select(t.kb_document)
        if query.source_id:
            stmt = stmt.where(d.source_id == query.source_id)
        if query.status:
            stmt = stmt.where(d.status == query.status.value)
        else:
            stmt = stmt.where(d.status != DocStatus.DELETED.value)
        if query.doc_type:
            stmt = stmt.where(d.doc_type == query.doc_type.value)
        if query.external_ref_prefix:
            prefix = query.external_ref_prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            stmt = stmt.where(d.external_ref.like(prefix + "%", escape="\\"))
        if query.cursor:
            ts, did = decode_cursor(query.cursor)
            stmt = stmt.where(sa.tuple_(d.updated_at, d.document_id) < sa.tuple_(ts, did))
        stmt = stmt.order_by(d.updated_at.desc(), d.document_id.desc()).limit(query.limit + 1)
        async with self._tx(product_id) as c:
            rows = (await c.execute(stmt)).all()
        items = [self._doc(r) for r in rows[: query.limit]]
        more = len(rows) > query.limit
        return DocumentPage(
            items, encode_cursor(items[-1].updated_at, items[-1].document_id) if more and items else None
        )

    async def status_counts(self, product_id: uuid.UUID, source_id: uuid.UUID | None = None) -> StatusCounts:
        d = t.kb_document.c
        stmt = sa.select(d.status, sa.func.count()).group_by(d.status)
        if source_id:
            stmt = stmt.where(d.source_id == source_id)
        async with self._tx(product_id) as c:
            rows = (await c.execute(stmt)).all()
        return StatusCounts({r[0]: int(r[1]) for r in rows})

    # ------------------------------------------------------------------ runs

    @staticmethod
    def _run(row: Any) -> SyncRun:
        return SyncRun(
            run_id=row.run_id,
            product_id=row.product_id,
            source_id=row.source_id,
            status=RunStatus(row.status),
            trigger=row.trigger,
            requested_by=row.requested_by,
            full_resync=row.full_resync,
            counters=row.counters or {},
            error=row.error,
            attempts=row.attempts,
            worker_id=row.worker_id,
            created_at=row.created_at,
            started_at=row.started_at,
            heartbeat_at=row.heartbeat_at,
            finished_at=row.finished_at,
        )

    async def enqueue_run(self, run: SyncRun) -> tuple[SyncRun, bool]:
        stmt = (
            pg.insert(t.kb_sync_run)
            .values(
                run_id=run.run_id,
                product_id=run.product_id,
                source_id=run.source_id,
                status=RunStatus.QUEUED.value,
                trigger=run.trigger,
                requested_by=run.requested_by,
                full_resync=run.full_resync,
            )
            .on_conflict_do_nothing(
                index_elements=[t.kb_sync_run.c.source_id],
                index_where=sa.text("status IN ('queued', 'running')"),
            )
            .returning(t.kb_sync_run.c.run_id)
        )
        async with self._tx(run.product_id) as c:
            created = (await c.execute(stmt)).first() is not None
            if created:
                row = (
                    await c.execute(sa.select(t.kb_sync_run).where(t.kb_sync_run.c.run_id == run.run_id))
                ).one()
            else:
                row = (
                    await c.execute(
                        sa.select(t.kb_sync_run).where(
                            t.kb_sync_run.c.source_id == run.source_id,
                            t.kb_sync_run.c.status.in_(["queued", "running"]),
                        )
                    )
                ).one()
        return self._run(row), created

    async def claim_run(self, worker_id: str) -> SyncRun | None:
        async with self._tx(None) as c:
            claim: sa.Select[Any] = sa.select(sa.literal_column("*")).select_from(
                _queue_function("claim_sync_run", worker_id)
            )
            row = (await c.execute(claim)).first()
        return self._run(row) if row and row.run_id else None

    @staticmethod
    def _owned_run(run_id: uuid.UUID, worker_id: str) -> sa.Update:
        """Only the worker that claimed a run may touch it: one whose run was reaped and claimed by another
        worker must not heartbeat, finish or release the new owner's run."""
        r = t.kb_sync_run.c
        return sa.update(t.kb_sync_run).where(
            r.run_id == run_id, r.status == RunStatus.RUNNING.value, r.worker_id == worker_id
        )

    async def heartbeat_run(
        self, product_id: uuid.UUID, run_id: uuid.UUID, counters: dict[str, int], *, worker_id: str
    ) -> bool:
        async with self._tx(product_id) as c:
            res = await c.execute(
                self._owned_run(run_id, worker_id).values(heartbeat_at=sa.func.now(), counters=counters)
            )
        return res.rowcount == 1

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
        async with self._tx(product_id) as c:
            await c.execute(
                self._owned_run(run_id, worker_id).values(
                    status=status.value, counters=counters, error=error, finished_at=sa.func.now()
                )
            )

    async def release_run(self, product_id: uuid.UUID, run_id: uuid.UUID, *, worker_id: str) -> bool:
        async with self._tx(product_id) as c:
            res = await c.execute(
                self._owned_run(run_id, worker_id).values(
                    status=RunStatus.QUEUED.value, worker_id=None, started_at=None, heartbeat_at=None
                )
            )
        return res.rowcount == 1

    async def cancel_run(self, product_id: uuid.UUID, run_id: uuid.UUID) -> bool:
        r = t.kb_sync_run.c
        async with self._tx(product_id) as c:
            res = await c.execute(
                sa.update(t.kb_sync_run)
                .where(r.run_id == run_id, r.status.in_(["queued", "running"]))
                .values(status=RunStatus.CANCELLED.value, finished_at=sa.func.now())
            )
        return res.rowcount == 1

    async def get_run(self, product_id: uuid.UUID, run_id: uuid.UUID) -> SyncRun | None:
        async with self._tx(product_id) as c:
            row = (await c.execute(sa.select(t.kb_sync_run).where(t.kb_sync_run.c.run_id == run_id))).first()
        return self._run(row) if row else None

    async def list_runs(self, product_id: uuid.UUID, source_id: uuid.UUID, limit: int = 20) -> list[SyncRun]:
        async with self._tx(product_id) as c:
            rows = (
                await c.execute(
                    sa.select(t.kb_sync_run)
                    .where(t.kb_sync_run.c.source_id == source_id)
                    .order_by(t.kb_sync_run.c.created_at.desc(), t.kb_sync_run.c.run_id.desc())
                    .limit(limit)
                )
            ).all()
        return [self._run(r) for r in rows]

    async def requeue_stale_runs(self, older_than_s: float, max_attempts: int) -> int:
        async with self._tx(None) as c:
            older = sa.func.make_interval(0, 0, 0, 0, 0, 0, older_than_s)
            res = await c.execute(sa.select(_queue_function("requeue_stale_sync_runs", older, max_attempts)))
            return int(res.scalar() or 0)

    @asynccontextmanager
    async def source_lock(self, source_id: uuid.UUID) -> AsyncIterator[bool]:
        """Session-level advisory lock held on a dedicated connection for the whole sync."""
        async with self._engine.connect() as conn:
            got = bool(
                (
                    await conn.execute(
                        sa.text("SELECT pg_try_advisory_lock(hashtextextended(:k, 0))"), {"k": str(source_id)}
                    )
                ).scalar()
            )
            try:
                yield got
            finally:
                if got:
                    await conn.execute(
                        sa.text("SELECT pg_advisory_unlock(hashtextextended(:k, 0))"), {"k": str(source_id)}
                    )

    # ------------------------------------------------------------------ idempotency

    async def idempotency_get(self, scope: str, key: str) -> IdempotencyRecord | None:
        i = t.kb_idempotency.c
        async with self._tx(None) as c:
            row = (await c.execute(sa.select(t.kb_idempotency).where(i.scope == scope, i.key == key))).first()
        if not row:
            return None
        return IdempotencyRecord(
            scope=row.scope,
            key=row.key,
            request_sha=row.request_sha,
            status_code=row.status_code,
            response=row.response,
            created_at=row.created_at,
        )

    async def idempotency_put(self, record: IdempotencyRecord) -> bool:
        stmt = (
            pg.insert(t.kb_idempotency)
            .values(
                scope=record.scope,
                key=record.key,
                request_sha=record.request_sha,
                status_code=record.status_code,
                response=record.response,
            )
            .on_conflict_do_nothing()
            .returning(t.kb_idempotency.c.key)
        )
        async with self._tx(None) as c:
            return (await c.execute(stmt)).first() is not None

    async def purge_idempotency(self, older_than_s: float) -> int:
        async with self._tx(None) as c:
            res = await c.execute(
                sa.delete(t.kb_idempotency).where(
                    t.kb_idempotency.c.created_at
                    < sa.func.now() - sa.func.make_interval(0, 0, 0, 0, 0, 0, older_than_s)
                )
            )
        return res.rowcount

    async def health(self) -> bool:
        try:
            async with self._engine.connect() as conn:
                await conn.execute(sa.text("SELECT 1"))
        except Exception:
            return False
        return True


class PgEmbeddingCache:
    """EmbeddingCache backed by kb_embedding_cache (float16, 2 KB per 1,024-dim vector)."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def get_many(self, model: str, version: int, shas: list[str]) -> dict[str, list[float]]:
        if not shas:
            return {}
        c_ = t.kb_embedding_cache.c
        async with self._engine.connect() as conn:
            rows = (
                await conn.execute(
                    sa.select(c_.content_sha, c_.vector).where(
                        c_.model == model,
                        c_.version == version,
                        c_.content_sha.in_([bytes.fromhex(s) for s in shas]),
                    )
                )
            ).all()
        from aegis_kb.embedding.base import l2_normalize

        return {r.content_sha.hex(): l2_normalize(unpack_f16(r.vector)) for r in rows}

    async def put_many(self, model: str, version: int, items: dict[str, list[float]]) -> None:
        if not items:
            return
        rows = [
            {"model": model, "version": version, "content_sha": bytes.fromhex(sha), "vector": pack_f16(vec)}
            for sha, vec in items.items()
        ]
        async with self._engine.begin() as conn:
            stmt = pg.insert(t.kb_embedding_cache).values(rows)
            cached = t.kb_embedding_cache.c.vector
            # First write wins (the same text under the same model gives the same vector, and two workers embedding it at
            # once must not churn the row), except when the stored vector has another size: that entry was written under
            # a different EMBED_DIM and CachedEmbedder treats it as a miss, so it has to be replaced or it would be
            # recomputed on every call and never healed.
            await conn.execute(
                stmt.on_conflict_do_update(
                    index_elements=["model", "version", "content_sha"],
                    set_={"vector": stmt.excluded.vector},
                    where=sa.func.octet_length(cached) != sa.func.octet_length(stmt.excluded.vector),
                )
            )
