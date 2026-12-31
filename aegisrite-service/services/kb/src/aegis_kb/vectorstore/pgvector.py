"""PostgreSQL + pgvector implementation of VectorStore (TRD section 11).

Layout
------
* One table per *generation*, ``<schema>.<table>__<model>_v<n>`` (the Qdrant collection name, with
  underscores), holding every product's chunks. Next to the full payload (``jsonb``, so a hit looks exactly
  like one from the other stores) it keeps the fields a filter reads as plain typed columns with btree/GIN
  indexes: product, document, doc type, ACL groups, sensitivity, update time, component and entity ids and
  the indexed ``extra`` keys. ``embedding`` is ``halfvec(dim)`` (cosine, HNSW with m/ef_construction from the
  settings) and ``sparse`` is ``sparsevec`` (the BM25 term weights, ranked by inner product, HNSW).
* ``<table>__active`` is a one-row table naming the generation reads and writes use. Activating a new
  generation is one ``UPDATE`` in one transaction: the pgvector counterpart of Qdrant's alias swap, and, unlike
  it, readers see either the old or the new generation, never a mix, and it needs only DML rights.
* Filters run *inside* the same statement as the ranking. HNSW is an approximate index that is scanned first
  and filtered afterwards, so a selective filter (one product among many, a narrow ACL) would return fewer
  rows than asked for. pgvector 0.8's iterative scan keeps walking the graph until enough rows pass the
  filter; it is on by default (``relaxed_order``) and set per query with ``SET LOCAL``.

Differences from Qdrant worth knowing
-------------------------------------
* The keyword score is the BM25 term-frequency weight summed over the query's terms; Qdrant also multiplies by
  an IDF it maintains. PostgreSQL has no collection statistics to hand an index, so rare and common terms weigh
  the same here; the retriever fuses the two lists by rank, which absorbs most of the difference.
* ``upsert`` is one transaction: a re-ingested document is replaced atomically instead of point by point.

Permissions: the service role normally has DML rights only. ``ensure_ready`` therefore creates the extension,
schema, pointer table and generation table *only when they are missing* and, if the role may not, says exactly
what a DBA has to run. Connection and SQL failures surface as :class:`DependencyUnavailable`, like Qdrant's.

Configuration (``vector_options``, JSON): ``iterative_scan`` (``relaxed_order`` | ``strict_order`` | ``off``) and
``max_scan_tuples`` (pgvector's cap on rows an iterative scan may visit, 20000 by default).
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC
from typing import TYPE_CHECKING, Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from aegis_kb.domain import EmbeddedChunk
from aegis_kb.errors import AegisError, DependencyUnavailable, ProviderError
from aegis_kb.vectorstore import pgvector_sql as q
from aegis_kb.vectorstore.base import Hit, SearchFilter, StoredPoint, build_payload

if TYPE_CHECKING:
    from aegis_kb.config import Settings
    from aegis_kb.providers.registry import BuildContext

log = logging.getLogger(__name__)

_UPSERT_BATCH = 128
_SCAN_MODES = ("relaxed_order", "strict_order", "off")
_OPTION_KEYS = ("iterative_scan", "max_scan_tuples")
_MIN_VERSION = (0, 7, 0)  # halfvec and sparsevec
_ITERATIVE_VERSION = (0, 8, 0)
_RETRY_STATES = frozenset({"40P01", "40001"})  # deadlock detected, serialization failure
_MAX_ATTEMPTS = 4


def _sqlstate(exc: BaseException) -> str | None:
    orig = getattr(exc, "orig", None)
    for obj in (orig, getattr(orig, "__cause__", None)):
        code = getattr(obj, "sqlstate", None) or getattr(obj, "pgcode", None)
        if code:
            return str(code)
    return None


def _describe(exc: Exception) -> str:
    # SQLAlchemy's own message carries the statement and its parameters: whole chunks and vectors
    if isinstance(exc, DBAPIError):
        return f"{type(exc.orig).__name__}: {exc.orig}"
    return f"{type(exc).__name__}: {exc}"


@asynccontextmanager
async def _guard(action: str) -> AsyncIterator[None]:
    try:
        yield
    except (AegisError, ValueError):
        raise
    except Exception as exc:
        message = f"vector store {action} failed: {_describe(exc)}"
        if re.search(r"expected \d+ dimensions", message):
            message += "; the generation was built for another embedding size: run `aegis-kb reindex`"
        raise DependencyUnavailable(message) from exc


def _uid(value: Any) -> uuid.UUID:
    return value if type(value) is uuid.UUID else uuid.UUID(str(value))


def _version(raw: str) -> tuple[int, ...]:
    return tuple(int(p) for p in re.findall(r"\d+", raw)[:3])


def _async_url(url: str) -> str:
    """``postgresql://`` is what most people paste; the service needs the asyncpg driver."""
    for prefix in ("postgresql://", "postgres://"):
        if url.startswith(prefix):
            return "postgresql+asyncpg://" + url[len(prefix) :]
    return url


def _parse_options(options: dict[str, Any]) -> tuple[str, int]:
    unknown = sorted(set(options) - set(_OPTION_KEYS))
    if unknown:
        raise ProviderError(
            f"vector_options for pgvector has unknown key(s) {', '.join(unknown)}; known: {', '.join(_OPTION_KEYS)}"
        )
    mode = str(options.get("iterative_scan", "relaxed_order"))
    if mode not in _SCAN_MODES:
        raise ProviderError(f"vector_options iterative_scan {mode!r} must be one of {', '.join(_SCAN_MODES)}")
    try:
        max_scan = int(options.get("max_scan_tuples", 20_000))
    except (TypeError, ValueError):
        raise ProviderError("vector_options max_scan_tuples must be an integer") from None
    return mode, max_scan


def _finite(score: object) -> float:
    """A similarity as a float; a zero vector makes pgvector's cosine distance NaN, which the other stores call 0."""
    x = float(score)  # type: ignore[arg-type]
    return x if x == x else 0.0


class PgVectorStore:
    def __init__(
        self,
        engine: AsyncEngine,
        *,
        schema: str,
        table: str,
        model: str,
        version: int,
        dim: int,
        hnsw_m: int = 16,
        hnsw_ef_construct: int = 128,
        hnsw_ef_search: int = 100,
        iterative_scan: str = "relaxed_order",
        max_scan_tuples: int = 20_000,
        owns_engine: bool = False,
        generation: str | None = None,
        pinned: bool = False,
        pgvector_version: tuple[int, ...] | None = None,
    ) -> None:
        self._engine = engine
        self._owns_engine = owns_engine
        self._schema = q.check_identifier(schema, "AEGIS_KB_PGVECTOR_SCHEMA")
        self._base = q.check_identifier(table, "AEGIS_KB_PGVECTOR_TABLE")
        if not 0 < dim <= q.MAX_DENSE_DIM:
            raise ProviderError(
                f"pgvector indexes at most {q.MAX_DENSE_DIM} half-precision dimensions; the embedding size is {dim}"
            )
        self._dim = dim
        self._table = generation or q.physical_name(self._base, model, version)  # what this handle writes to
        self._pinned = pinned  # a generation handle reads its own table until it is activated
        self._m = hnsw_m
        self._efc = hnsw_ef_construct
        self._ef = hnsw_ef_search
        self._iterative = iterative_scan
        self._max_scan = max_scan_tuples
        self._pgv_version = pgvector_version
        self._pointer = q.qualified(self._schema, f"{self._base}__active")
        self._pointer_name = f"{self._base}__active"
        self._lock_key = f"{self._schema}.{self._base}"

    # ------------------------------------------------------------------ construction

    @classmethod
    def from_settings(cls, settings: Settings, ctx: BuildContext) -> PgVectorStore:
        """Own pool when ``PGVECTOR_URL`` is set; otherwise the metadata repository's pool (same database)."""
        from aegis_kb.db.pg import make_engine

        mode, max_scan = _parse_options(settings.vector_options)
        owns = True
        if settings.pgvector_url:
            engine = make_engine(settings, url=_async_url(settings.pgvector_url))
        elif (shared := ctx.shared.get("pg_engine")) is not None:
            engine, owns = shared, False  # its owner disposes it
        else:
            engine = make_engine(settings)
        store = cls(
            engine,
            schema=settings.pgvector_schema,
            table=settings.pgvector_table,
            model=settings.embed_model,
            version=settings.embed_version,
            dim=settings.embed_dim,
            hnsw_m=settings.hnsw_m,
            hnsw_ef_construct=settings.hnsw_ef_construct,
            hnsw_ef_search=settings.hnsw_ef_search,
            iterative_scan=mode,
            max_scan_tuples=max_scan,
            owns_engine=owns,
        )
        if owns:
            ctx.on_close(store.aclose)
        return store

    @classmethod
    def from_url(
        cls,
        url: str,
        *,
        schema: str = "public",
        table: str = "kb_chunks",
        model: str,
        version: int,
        dim: int,
        hnsw_m: int = 16,
        hnsw_ef_construct: int = 128,
        hnsw_ef_search: int = 100,
        options: dict[str, Any] | None = None,
        pool_size: int = 5,
    ) -> PgVectorStore:
        from sqlalchemy.ext.asyncio import create_async_engine

        mode, max_scan = _parse_options(options or {})
        engine = create_async_engine(
            _async_url(url),
            pool_size=pool_size,
            max_overflow=2,
            pool_pre_ping=True,
            hide_parameters=True,
            connect_args={"server_settings": {"application_name": "aegis-kb"}},
        )
        return cls(
            engine,
            schema=schema,
            table=table,
            model=model,
            version=version,
            dim=dim,
            hnsw_m=hnsw_m,
            hnsw_ef_construct=hnsw_ef_construct,
            hnsw_ef_search=hnsw_ef_search,
            iterative_scan=mode,
            max_scan_tuples=max_scan,
            owns_engine=True,
        )

    async def aclose(self) -> None:
        if self._owns_engine:
            await self._engine.dispose()

    @property
    def generation(self) -> str:
        return self._table

    # ------------------------------------------------------------------ lifecycle

    async def ensure_ready(self) -> None:
        """Create what is missing (extension, schema, pointer, first generation); verify the layout."""
        async with _guard("start-up"):
            await self._ensure_extension()
            await self._ensure_tables()

    async def _ensure_extension(self) -> None:
        async with self._engine.begin() as conn:
            version = await self._extension_version(conn)
        if version is None:
            try:
                async with self._engine.begin() as conn:
                    await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
            except DBAPIError as exc:
                raise ProviderError(
                    "the pgvector extension is not installed in this database and role "
                    f"{await self._current_user()!r} cannot create it ({_describe(exc)}). A DBA must run once, "
                    "as a superuser: CREATE EXTENSION vector;  (PostgreSQL needs pgvector 0.8 or newer, for "
                    "example the pgvector/pgvector:pg16 image or the postgresql-16-pgvector package)"
                ) from exc
            async with self._engine.begin() as conn:
                version = await self._extension_version(conn)
        if version is None or _version(version) < _MIN_VERSION:
            raise ProviderError(
                f"pgvector {version or '(unknown)'} is installed; halfvec and sparsevec need 0.7.0 or newer and "
                "iterative index scans need 0.8.0: after upgrading the package run ALTER EXTENSION vector UPDATE;"
            )
        self._pgv_version = _version(version)
        async with self._engine.begin() as conn:
            found = (await conn.execute(text("SELECT to_regtype('halfvec') IS NOT NULL"))).scalar_one()
        if found is not True:
            raise ProviderError(
                "the vector extension is installed in a schema that is not on this role's search_path, so the "
                "halfvec type cannot be found: ALTER ROLE <role> SET search_path = public, <extension schema>;"
            )

    async def _current_user(self) -> str:
        async with self._engine.begin() as conn:
            return str((await conn.execute(text("SELECT current_user"))).scalar_one())

    @staticmethod
    async def _extension_version(conn: AsyncConnection) -> str | None:
        row = (
            await conn.execute(text("SELECT extversion FROM pg_extension WHERE extname = 'vector'"))
        ).first()
        return str(row[0]) if row else None

    async def _ensure_tables(self) -> None:
        try:
            async with self._engine.begin() as conn:
                # several workers start together: serialise the first-start DDL so only one creates
                await conn.execute(
                    text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": self._lock_key}
                )
                await self._create_missing(conn)
                self._table = await self._active_table(conn) or self._table
                actual = await self._table_dim(conn, self._table)
        except DBAPIError as exc:
            if _sqlstate(exc) != "42501":
                raise
            role = await self._current_user()
            raise ProviderError(
                f"role {role!r} may not create the vector tables in schema {self._schema!r} ({_describe(exc)}). "
                f"A DBA must run: CREATE SCHEMA IF NOT EXISTS {q.quote(self._schema)}; "
                f"GRANT USAGE, CREATE ON SCHEMA {q.quote(self._schema)} TO {q.quote(role)};"
            ) from exc
        if actual != self._dim:
            raise DependencyUnavailable(
                f"table {self._table} holds {actual}-dim vectors but the service is configured for {self._dim}; "
                "run `aegis-kb reindex` to build a new generation"
            )

    async def _create_missing(self, conn: AsyncConnection) -> None:
        """Each object is created only if absent: a DML-only role must be able to start against a DBA-made layout."""
        if not await self._exists(conn, q.quote(self._schema), is_schema=True):
            await conn.execute(text(q.create_schema_sql(self._schema)))
        if not await self._exists(conn, self._pointer):
            await conn.execute(text(q.create_pointer_sql(self._pointer)))
        active = await self._active_table(conn)
        target = active or self._table
        if not await self._exists(conn, q.qualified(self._schema, target)):
            if active:
                # never recreate it: an empty table here would look like an empty knowledge base while the metadata
                # database still marks every document as indexed, and nothing would re-ingest them
                raise ProviderError(
                    f"the pointer table says reads use {target!r}, which no longer exists. Restore it from a backup, "
                    "or point the generation back at one that exists, then run aegis-kb copy-store or load-pack --force"
                )
            await self._create_table(conn, target, self._dim)
        await conn.execute(text(q.seed_pointer_sql(self._pointer)), {"g": target})

    async def _exists(self, conn: AsyncConnection, qualified_name: str, *, is_schema: bool = False) -> bool:
        probe = (
            "SELECT to_regnamespace(:n) IS NOT NULL" if is_schema else "SELECT to_regclass(:n) IS NOT NULL"
        )
        return bool((await conn.execute(text(probe), {"n": qualified_name})).scalar_one())

    async def _create_table(self, conn: AsyncConnection, table: str, dim: int) -> None:
        for statement in q.create_table_statements(self._schema, table, dim, self._m, self._efc):
            await conn.execute(text(statement))

    async def _active_table(self, conn: AsyncConnection) -> str | None:
        row = (await conn.execute(text(q.active_table_sql(self._pointer)))).first()
        return str(row[0]) if row else None

    async def _table_dim(self, conn: AsyncConnection, table: str) -> int | None:
        row = (
            await conn.execute(
                text(
                    "SELECT format_type(atttypid, atttypmod) FROM pg_attribute "
                    "WHERE attrelid = to_regclass(:t) AND attname = 'embedding' AND NOT attisdropped"
                ),
                {"t": q.qualified(self._schema, table)},
            )
        ).first()
        match = re.fullmatch(r"halfvec\((\d+)\)", row[0]) if row else None
        return int(match.group(1)) if match else None

    # ------------------------------------------------------------------ plumbing

    async def _read_table(self, conn: AsyncConnection) -> str:
        """The table this handle uses: the active generation, unless the handle is pinned to its own."""
        if self._pinned:
            return self._table
        return await self._active_table(conn) or self._table

    @asynccontextmanager
    async def _tx(self, action: str) -> AsyncIterator[tuple[AsyncConnection, str]]:
        async with _guard(action), self._engine.begin() as conn:
            yield conn, q.qualified(self._schema, await self._read_table(conn))

    async def _tuned(self, conn: AsyncConnection, ef: int) -> None:
        """Per-query HNSW settings; ``set_config(..., true)`` is ``SET LOCAL`` with a bound value."""
        settings = {"hnsw.ef_search": str(max(1, min(ef, 1000)))}
        if await self._supports_iterative(conn):
            settings["hnsw.iterative_scan"] = self._iterative
            settings["hnsw.max_scan_tuples"] = str(self._max_scan)
        for name, value in settings.items():
            await conn.execute(text("SELECT set_config(:name, :value, true)"), {"name": name, "value": value})

    async def _supports_iterative(self, conn: AsyncConnection) -> bool:
        if self._pgv_version is None:
            raw = await self._extension_version(conn)
            self._pgv_version = _version(raw) if raw else ()
        if self._pgv_version < _ITERATIVE_VERSION and self._iterative != "off":
            log.warning(
                "pgvector %s has no iterative index scans (0.8.0): selective filters may return fewer rows than asked",
                ".".join(map(str, self._pgv_version)),
            )
            self._iterative = "off"
        return self._pgv_version >= _ITERATIVE_VERSION

    # ------------------------------------------------------------------ writes

    async def upsert(self, chunks: list[EmbeddedChunk]) -> None:
        if not chunks:
            return
        # a stable order makes concurrent writers of overlapping chunks take row locks in the same sequence
        rows = sorted((self._row(ec) for ec in chunks), key=lambda r: str(r["chunk_id"]))
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            try:
                async with self._tx("write") as (conn, table):
                    statement = text(q.upsert_sql(table))
                    for i in range(0, len(rows), _UPSERT_BATCH):
                        await conn.execute(statement, rows[i : i + _UPSERT_BATCH])
                return
            except DependencyUnavailable as exc:
                if attempt == _MAX_ATTEMPTS or _sqlstate(exc.__cause__ or exc) not in _RETRY_STATES:
                    raise
                await asyncio.sleep(0.05 * attempt)

    @staticmethod
    def _row(ec: EmbeddedChunk) -> dict[str, Any]:
        c = ec.chunk
        extra = c.extra
        updated = c.updated_at if c.updated_at.tzinfo else c.updated_at.replace(tzinfo=UTC)
        row: dict[str, Any] = {
            "chunk_id": c.chunk_id,
            "product_id": c.product_id,
            "document_id": c.document_id,
            "doc_type": c.doc_type.value,
            "acl_groups": list(c.acl_groups),
            "sensitivity": int(c.sensitivity),
            "updated_at": updated,
            "component_ids": list(c.component_ids),
            "entity_ids": list(c.entity_ids),
            # only strings can equal a filter value (same as the other stores)
            **{
                col: extra[k] if isinstance(extra.get(k), str) else None for k, col in q.EXTRA_COLUMNS.items()
            },
            "payload": json.dumps(build_payload(ec)),
            "embedding": q.vector_literal(ec.dense),
            "sparse": q.sparse_literal(ec.sparse_indices, ec.sparse_values),
        }
        return row

    async def delete_stale(self, product_id: uuid.UUID, document_id: uuid.UUID, keep_version: str) -> None:
        async with self._tx("write") as (conn, table):
            await conn.execute(
                text(q.delete_stale_sql(table)), {"p": product_id, "d": document_id, "v": keep_version}
            )

    async def delete_document(self, product_id: uuid.UUID, document_id: uuid.UUID) -> None:
        async with self._tx("write") as (conn, table):
            await conn.execute(text(q.delete_document_sql(table)), {"p": product_id, "d": document_id})

    async def delete_product(self, product_id: uuid.UUID) -> None:
        async with self._tx("write") as (conn, table):
            await conn.execute(text(q.delete_product_sql(table)), {"p": product_id})

    async def set_acl(
        self, product_id: uuid.UUID, document_id: uuid.UUID, acl_groups: list[str], sensitivity: int
    ) -> None:
        async with self._tx("write") as (conn, table):
            await conn.execute(
                text(q.set_acl_sql(table)),
                {"p": product_id, "d": document_id, "g": list(acl_groups), "s": int(sensitivity)},
            )

    # ------------------------------------------------------------------ reads

    async def search_dense(self, vector: list[float], flt: SearchFilter, limit: int, ef: int) -> list[Hit]:
        where, params = q.filter_sql(flt)
        async with self._tx("read") as (conn, table):
            # without iterative scans the index never returns more than ef_search candidates
            await self._tuned(conn, max(ef, limit))
            rows = await conn.execute(
                text(q.dense_sql(table, where)), {**params, "q": q.vector_literal(vector), "n": limit}
            )
            return [Hit(_uid(r[0]), _finite(r[2]), dict(r[1])) for r in rows]

    async def search_sparse(
        self, indices: list[int], values: list[float], flt: SearchFilter, limit: int
    ) -> list[Hit]:
        query = q.sparse_literal(indices, values)
        if query is None:
            return []
        where, params = q.filter_sql(flt)
        async with self._tx("read") as (conn, table):
            await self._tuned(conn, max(self._ef, limit))
            rows = await conn.execute(text(q.sparse_sql(table, where)), {**params, "q": query, "n": limit})
            return [Hit(_uid(r[0]), _finite(r[2]), dict(r[1])) for r in rows]

    async def find(self, flt: SearchFilter, limit: int) -> list[Hit]:
        where, params = q.filter_sql(flt)
        async with self._tx("read") as (conn, table):
            rows = await conn.execute(text(q.find_sql(table, where)), {**params, "n": limit})
            return [Hit(_uid(r[0]), 0.0, dict(r[1])) for r in rows]

    async def count(self, product_id: uuid.UUID | None = None) -> int:
        async with self._tx("read") as (conn, table):
            result = await conn.execute(
                text(q.count_sql(table, one_product=product_id is not None)),
                {"p": product_id} if product_id is not None else {},
            )
            return int(result.scalar_one())

    async def health(self) -> bool:
        try:
            async with self._engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
        except Exception:
            return False
        return True

    # ------------------------------------------------------------------ generations

    async def scan(self, batch: int = 256) -> AsyncIterator[list[StoredPoint]]:
        """Keyset pagination by chunk id: each page is its own short transaction, so re-embedding a large
        generation never holds a snapshot (or a cursor) open for the whole run."""
        last = uuid.UUID(int=0)
        async with _guard("read"), self._engine.begin() as conn:
            # fixed for the whole scan: an activation in between must not mix two generations
            table = q.qualified(self._schema, await self._read_table(conn))
        while True:
            async with _guard("read"), self._engine.begin() as conn:
                rows = (await conn.execute(text(q.scan_sql(table)), {"last": last, "n": batch})).all()
            if not rows:
                return
            yield [StoredPoint(_uid(r[0]), dict(r[1])) for r in rows]
            last = rows[-1][0]
            if len(rows) < batch:
                return

    async def create_generation(self, name: str, dim: int | None = None) -> PgVectorStore:
        table = self._generation_table(name)
        new_dim = dim or self._dim
        if not 0 < new_dim <= q.MAX_DENSE_DIM:
            raise ProviderError(
                f"pgvector indexes at most {q.MAX_DENSE_DIM} half-precision dimensions; asked for {new_dim}"
            )
        async with _guard("create generation"), self._engine.begin() as conn:
            await conn.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": self._lock_key}
            )
            if await self._exists(conn, q.qualified(self._schema, table)):
                raise ValueError(f"generation {name} already exists")
            await self._create_table(conn, table, new_dim)
        handle = copy.copy(self)  # same engine and settings, its own table
        handle._table, handle._dim, handle._pinned, handle._owns_engine = table, new_dim, True, False
        return handle

    async def activate_generation(self, generation: Any) -> None:
        table: str = generation._table
        async with _guard("activate generation"), self._engine.begin() as conn:
            if not await self._exists(conn, q.qualified(self._schema, table)):
                raise ValueError(f"generation {table} does not exist")
            # one statement: readers see the old generation or the new one, never a mix
            await conn.execute(text(q.activate_sql(self._pointer)), {"g": table})
        self._table = table
        self._dim = generation._dim

    async def drop_generation(self, name: str) -> None:
        table = self._generation_table(name)
        async with _guard("drop generation"), self._engine.begin() as conn:
            row = (await conn.execute(text(q.active_table_sql(self._pointer, lock=True)))).first()
            if row is not None and row[0] == table:
                raise ValueError("cannot drop the active generation")
            await conn.execute(text(q.drop_table_sql(q.qualified(self._schema, table))))

    def _generation_table(self, name: str) -> str:
        table = q.generation_table(self._base, name)
        if table == self._pointer_name:
            raise ValueError(f"{name!r} is reserved for the pointer table")
        return table
