"""Qdrant implementation of VectorStore.

Layout
------
* One collection holds every product's chunks (multi-tenant): ``product_id`` is a *tenant*
  payload index, so tenant filters are applied inside the HNSW traversal, not after it.
* Two named vectors per point: ``dense`` (float16, cosine, HNSW m/ef_construct from settings,
  mirroring the TRD's halfvec(1024) + HNSW) and ``sparse`` (BM25 term frequencies, IDF applied
  by Qdrant). Hybrid fusion happens in the retriever, so the same code serves pgvector later.
* Reads and writes go through an *alias* (``kb_chunks``) that points at a versioned physical
  collection (``kb_chunks__<model>_v<n>``). An embedding-model change builds a new physical
  collection in the background and flips the alias atomically: the Qdrant equivalent of the
  TRD's "add a new column, backfill, switch reads, drop the old one".

Atomicity note: Qdrant has no multi-statement transactions. A document's chunks have
deterministic ids, so re-ingesting overwrites them point by point; chunks that no longer exist
are deleted straight after. A reader can briefly see old and new chunks of the same document.
pgvector will make that swap transactional.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import AsyncIterator
from typing import Any

from qdrant_client import AsyncQdrantClient, models
from qdrant_client.http.exceptions import UnexpectedResponse

from aegis_kb.domain import EmbeddedChunk
from aegis_kb.errors import DependencyUnavailable
from aegis_kb.vectorstore.base import (
    INDEXED_EXTRA_KEYS,
    Hit,
    SearchFilter,
    StoredPoint,
    build_payload,
)

DENSE = "dense"
SPARSE = "sparse"
_UPSERT_BATCH = 128

_KEYWORD_FIELDS = (
    "document_id",
    "source_id",
    "doc_type",
    "acl_groups",
    "component_ids",
    "entity_ids",
    "doc_version",
    *(f"extra.{k}" for k in INDEXED_EXTRA_KEYS),
)


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def physical_name(alias: str, model: str, version: int) -> str:
    return f"{alias}__{slug(model)}_v{version}"


def _eq(key: str, value: str) -> models.FieldCondition:
    return models.FieldCondition(key=key, match=models.MatchValue(value=value))


def _any(key: str, values: Any) -> models.FieldCondition:
    return models.FieldCondition(key=key, match=models.MatchAny(any=sorted(values)))


def to_qdrant_filter(flt: SearchFilter) -> models.Filter:
    """Always scoped by product, ACL group and sensitivity ceiling: see SearchFilter."""
    must: list[models.Condition] = [
        _any("product_id", {str(p) for p in flt.product_ids}),
        _any("acl_groups", flt.groups),
        models.FieldCondition(key="sensitivity", range=models.Range(lte=flt.max_sensitivity)),
    ]
    if flt.doc_types:
        must.append(_any("doc_type", flt.doc_types))
    if flt.component_ids:
        must.append(_any("component_ids", flt.component_ids))
    if flt.entity_ids:
        must.append(_any("entity_ids", flt.entity_ids))
    if flt.updated_after is not None:
        must.append(
            models.FieldCondition(key="updated_at", range=models.DatetimeRange(gte=flt.updated_after))
        )
    must.extend(_eq(f"extra.{k}", v) for k, v in flt.extra_equals)
    if flt.extra_any:
        must.append(models.Filter(should=[_eq(f"extra.{k}", v) for k, v in flt.extra_any]))
    return models.Filter(must=must)


def _doc_filter(
    product_id: uuid.UUID, document_id: uuid.UUID, *, not_version: str | None = None
) -> models.Filter:
    must = [_eq("product_id", str(product_id)), _eq("document_id", str(document_id))]
    must_not = [_eq("doc_version", not_version)] if not_version else None
    return models.Filter(must=must, must_not=must_not)


class QdrantStore:
    def __init__(
        self,
        client: AsyncQdrantClient,
        *,
        alias: str,
        collection: str,
        dim: int,
        hnsw_m: int = 16,
        hnsw_ef_construct: int = 128,
        pinned: bool = False,
    ) -> None:
        self._c = client
        self._alias = alias
        self._collection = collection  # physical collection this handle writes to
        self._dim = dim
        self._m = hnsw_m
        self._efc = hnsw_ef_construct
        self._pinned = pinned  # a generation handle reads its own collection until it is activated

    @classmethod
    def from_url(
        cls,
        url: str,
        *,
        api_key: str | None,
        timeout_s: float,
        alias: str,
        model: str,
        version: int,
        dim: int,
        hnsw_m: int,
        hnsw_ef_construct: int,
    ) -> QdrantStore:
        client = AsyncQdrantClient(
            url=url, api_key=api_key, timeout=int(timeout_s), check_compatibility=False
        )
        return cls(
            client,
            alias=alias,
            collection=physical_name(alias, model, version),
            dim=dim,
            hnsw_m=hnsw_m,
            hnsw_ef_construct=hnsw_ef_construct,
        )

    async def aclose(self) -> None:
        await self._c.close()

    @property
    def generation(self) -> str:
        return self._collection

    @property
    def _target(self) -> str:
        """What reads go to: the alias (follows activations), or a pinned generation's own collection."""
        return self._collection if self._pinned else self._alias

    # ------------------------------------------------------------------ lifecycle

    async def ensure_ready(self) -> None:
        """Create the physical collection and alias on first start; verify the layout afterwards."""
        try:
            target = await self._alias_target()
            if target is None:
                # The API and the worker start together on a new install: whichever is second finds the other
                # has created the collection (409) or pointed the alias first, and that is what it wanted.
                if not await self._c.collection_exists(self._collection):
                    try:
                        await self._create_collection(self._collection)
                    except UnexpectedResponse as exc:
                        if exc.status_code != 409:
                            raise
                try:
                    await self._point_alias_at(self._collection)
                except UnexpectedResponse:
                    if await self._alias_target() is None:
                        raise
                return
            self._collection = target
            info = await self._c.get_collection(target)
            vectors = info.config.params.vectors
            size = vectors[DENSE].size if isinstance(vectors, dict) and DENSE in vectors else None
            if size != self._dim:
                raise DependencyUnavailable(
                    f"collection {target} holds {size}-dim vectors but the service is configured for {self._dim}; "
                    "run `aegis-kb reindex` to build a new generation"
                )
        except DependencyUnavailable:
            raise
        except Exception as exc:
            raise DependencyUnavailable(f"vector store unavailable: {type(exc).__name__}: {exc}") from exc

    async def _create_collection(self, name: str, dim: int | None = None) -> None:
        await self._c.create_collection(
            collection_name=name,
            vectors_config={
                DENSE: models.VectorParams(
                    size=dim or self._dim,
                    distance=models.Distance.COSINE,
                    datatype=models.Datatype.FLOAT16,
                    hnsw_config=models.HnswConfigDiff(m=self._m, ef_construct=self._efc),
                )
            },
            sparse_vectors_config={SPARSE: models.SparseVectorParams(modifier=models.Modifier.IDF)},
            on_disk_payload=True,
        )
        schemas: dict[str, Any] = {
            "product_id": models.KeywordIndexParams(type=models.KeywordIndexType.KEYWORD, is_tenant=True),
            "sensitivity": models.PayloadSchemaType.INTEGER,
            "updated_at": models.PayloadSchemaType.DATETIME,
            **dict.fromkeys(_KEYWORD_FIELDS, models.PayloadSchemaType.KEYWORD),
        }
        # Index operations are applied in order. Queue all but the last with wait=False and wait on
        # the last one: when this returns, every index exists (waiting on each cost ~0.5 s server-side).
        fields = list(schemas.items())
        for f, s in fields[:-1]:
            await self._c.create_payload_index(name, f, field_schema=s, wait=False)
        last_field, last_schema = fields[-1]
        await self._c.create_payload_index(name, last_field, field_schema=last_schema, wait=True)

    async def _alias_target(self) -> str | None:
        aliases = await self._c.get_aliases()
        for a in aliases.aliases:
            if a.alias_name == self._alias:
                return a.collection_name
        return None

    async def _point_alias_at(self, collection: str) -> None:
        ops: list[models.AliasOperations] = []
        current = await self._alias_target()
        if current is not None:
            ops.append(models.DeleteAliasOperation(delete_alias=models.DeleteAlias(alias_name=self._alias)))
        ops.append(
            models.CreateAliasOperation(
                create_alias=models.CreateAlias(collection_name=collection, alias_name=self._alias)
            )
        )
        await self._c.update_collection_aliases(change_aliases_operations=ops)  # one atomic request

    # ------------------------------------------------------------------ writes

    async def upsert(self, chunks: list[EmbeddedChunk]) -> None:
        for i in range(0, len(chunks), _UPSERT_BATCH):
            points = []
            for ec in chunks[i : i + _UPSERT_BATCH]:
                vector: dict[str, Any] = {DENSE: ec.dense}
                if ec.sparse_indices:
                    vector[SPARSE] = models.SparseVector(indices=ec.sparse_indices, values=ec.sparse_values)
                points.append(
                    models.PointStruct(id=str(ec.chunk.chunk_id), vector=vector, payload=build_payload(ec))
                )
            await self._write(lambda pts=points: self._c.upsert(self._collection, points=pts, wait=True))

    async def delete_stale(self, product_id: uuid.UUID, document_id: uuid.UUID, keep_version: str) -> None:
        flt = _doc_filter(product_id, document_id, not_version=keep_version)
        await self._write(
            lambda: self._c.delete(
                self._collection, points_selector=models.FilterSelector(filter=flt), wait=True
            )
        )

    async def delete_document(self, product_id: uuid.UUID, document_id: uuid.UUID) -> None:
        flt = _doc_filter(product_id, document_id)
        await self._write(
            lambda: self._c.delete(
                self._collection, points_selector=models.FilterSelector(filter=flt), wait=True
            )
        )

    async def delete_product(self, product_id: uuid.UUID) -> None:
        flt = models.Filter(must=[_eq("product_id", str(product_id))])
        await self._write(
            lambda: self._c.delete(
                self._collection, points_selector=models.FilterSelector(filter=flt), wait=True
            )
        )

    async def set_acl(
        self, product_id: uuid.UUID, document_id: uuid.UUID, acl_groups: list[str], sensitivity: int
    ) -> None:
        flt = _doc_filter(product_id, document_id)
        await self._write(
            lambda: self._c.set_payload(
                self._collection,
                payload={"acl_groups": acl_groups, "sensitivity": int(sensitivity)},
                points=flt,
                wait=True,
            )
        )

    @staticmethod
    async def _write(op: Any) -> Any:
        try:
            return await op()
        except Exception as exc:
            raise DependencyUnavailable(f"vector store write failed: {type(exc).__name__}: {exc}") from exc

    # ------------------------------------------------------------------ reads

    async def search_dense(self, vector: list[float], flt: SearchFilter, limit: int, ef: int) -> list[Hit]:
        res = await self._read(
            lambda: self._c.query_points(
                self._target,
                query=vector,
                using=DENSE,
                query_filter=to_qdrant_filter(flt),
                limit=limit,
                with_payload=True,
                search_params=models.SearchParams(hnsw_ef=ef),
            )
        )
        return [Hit(uuid.UUID(str(p.id)), float(p.score), dict(p.payload or {})) for p in res.points]

    async def search_sparse(
        self, indices: list[int], values: list[float], flt: SearchFilter, limit: int
    ) -> list[Hit]:
        if not indices:
            return []
        res = await self._read(
            lambda: self._c.query_points(
                self._target,
                query=models.SparseVector(indices=indices, values=values),
                using=SPARSE,
                query_filter=to_qdrant_filter(flt),
                limit=limit,
                with_payload=True,
            )
        )
        return [Hit(uuid.UUID(str(p.id)), float(p.score), dict(p.payload or {})) for p in res.points]

    async def find(self, flt: SearchFilter, limit: int) -> list[Hit]:
        points, _ = await self._read(
            lambda: self._c.scroll(
                self._target,
                scroll_filter=to_qdrant_filter(flt),
                limit=limit,
                with_payload=True,
                order_by=models.OrderBy(key="updated_at", direction=models.Direction.DESC),
            )
        )
        return [Hit(uuid.UUID(str(p.id)), 0.0, dict(p.payload or {})) for p in points]

    async def count(self, product_id: uuid.UUID | None = None) -> int:
        flt = models.Filter(must=[_eq("product_id", str(product_id))]) if product_id else None
        res = await self._read(lambda: self._c.count(self._target, count_filter=flt, exact=True))
        return int(res.count)

    @staticmethod
    async def _read(op: Any) -> Any:
        try:
            return await op()
        except Exception as exc:
            raise DependencyUnavailable(f"vector store read failed: {type(exc).__name__}: {exc}") from exc

    async def health(self) -> bool:
        try:
            await self._c.get_collections()
        except Exception:
            return False
        return True

    # ------------------------------------------------------------------ generations

    async def scan(self, batch: int = 256) -> AsyncIterator[list[StoredPoint]]:
        offset: Any = None
        while True:
            points, offset = await self._read(
                lambda off=offset: self._c.scroll(self._target, limit=batch, offset=off, with_payload=True)
            )
            if points:
                yield [StoredPoint(uuid.UUID(str(p.id)), dict(p.payload or {})) for p in points]
            if offset is None:
                return

    async def create_generation(self, name: str, dim: int | None = None) -> QdrantStore:
        await self._create_collection(name, dim)
        return QdrantStore(
            self._c,
            alias=self._alias,
            collection=name,
            dim=dim or self._dim,
            hnsw_m=self._m,
            hnsw_ef_construct=self._efc,
            pinned=True,
        )

    async def activate_generation(self, generation: Any) -> None:
        await self._point_alias_at(generation._collection)  # one atomic alias swap
        self._collection = generation._collection
        self._dim = generation._dim

    async def drop_generation(self, name: str) -> None:
        if name == await self._alias_target():
            raise ValueError("cannot drop the active generation")
        await self._c.delete_collection(name)
