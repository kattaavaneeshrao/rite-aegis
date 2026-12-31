"""Pure builders for the Elasticsearch and OpenSearch vector stores: names, index mappings, queries, the
translation of a :class:`SearchFilter` and the parsing of responses. Nothing here talks to a server, so all of
it is unit-tested without a container (the transport and error handling live in ``search_engine``).

The two engines share the REST surface the store needs (bulk, alias swaps, ``_delete_by_query``, ``rank_feature``
queries) and differ in a handful of places, which the two :class:`Dialect` classes own: the dense vector mapping
and its kNN query, the credential header, the minimum version, and how a server is recognised.

Every *value* (ids, groups, the query vector, the filter) is a JSON value of a request body; index and alias names
are the only text that reaches a URL, and they went through :func:`check_index_prefix` / :func:`generation_index`
(lower-case letters, digits, ``_``, ``-``, ``.``), so they cannot carry a wildcard or a path.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, ClassVar

from aegis_kb.domain import EmbeddedChunk
from aegis_kb.errors import ProviderError
from aegis_kb.vectorstore.base import INDEXED_EXTRA_KEYS, Hit, SearchFilter, build_payload, generation_name

Json = dict[str, Any]

DENSE = "dense"
SPARSE = "sparse"
PAYLOAD = "payload"

# The query vector is the only input the engines bound: ``k`` and ``num_candidates`` stop at 10,000 and so does a page.
MAX_WINDOW = 10_000
# A bool query is limited to 1,024 clauses (``indices.query.bool.max_clause_count``; newer Elasticsearch derives a
# larger default from the heap, OpenSearch keeps 1,024). Each query term is one ``rank_feature`` clause and the
# security filter needs a few more, so a query keeps its heaviest terms up to this many.
MAX_SPARSE_TERMS = 1000
# Lucene refuses a single keyword term over 32,766 bytes; a value of 8,191 characters is under it in any encoding.
KEYWORD_IGNORE_ABOVE = 8191

_PREFIX = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_MAX_NAME = 200  # engines allow 255 bytes; a shortened name keeps a hash of the full one


# ---------------------------------------------------------------------------------------------- names


def check_index_prefix(value: str, setting: str) -> str:
    if not _PREFIX.fullmatch(value) or "__" in value:
        raise ProviderError(
            f"{setting} {value!r} is not a usable index name: use lower-case letters, digits, '-' and '_' "
            "(no '__', which separates the generation), starting with a letter or digit, at most 64 characters"
        )
    return value


def fit(name: str) -> str:
    if len(name) <= _MAX_NAME:
        return name
    return f"{name[: _MAX_NAME - 9]}-{hashlib.sha1(name.encode(), usedforsecurity=False).hexdigest()[:8]}"


def physical_name(prefix: str, model: str, version: int) -> str:
    """``kb_chunks__baai-bge-m3_v2``: the same shape as the Qdrant collection name."""
    return fit(generation_name(prefix, model, version))


def generation_index(prefix: str, name: str) -> str:
    """A caller-chosen generation name as an index name that always starts with ``<prefix>__``.

    The prefix is what stops ``drop_generation`` from ever touching an index that is not one of ours (and keeps a
    wildcard or a path out of a URL); the function is idempotent, so a handle's own ``generation`` can be passed
    back in."""
    cleaned = re.sub(r"[^a-z0-9_.-]+", "-", name.lower()).strip("-_.")
    head = f"{prefix}__"
    return fit(cleaned if cleaned.startswith(head) else head + cleaned)


# ---------------------------------------------------------------------------------------------- filter


def _terms(field: str, values: Any) -> Json:
    return {"terms": {field: sorted(values)}}


# ``date_nanos`` holds 1970-01-01 to 2262-04-11: a timestamp outside it (a source document dated year 1, or a caller's
# ``updated_after`` of 0001-01-01) is clamped to the edge instead of failing the request. The true value stays in the payload.
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_LAST = datetime(2262, 4, 11, 23, 47, 16, tzinfo=UTC)


def utc_iso(moment: datetime) -> str:
    moment = moment if moment.tzinfo else moment.replace(tzinfo=UTC)
    return min(max(moment, _EPOCH), _LAST).isoformat()


def filter_clauses(flt: SearchFilter) -> list[Json]:
    """The meaning of a SearchFilter as bool-filter clauses: it must equal ``vectorstore.memory.matches``.

    Product, ACL group and the sensitivity ceiling are unconditional (a SearchFilter cannot be built without
    them); the rest are added only when set. ``extra_equals`` must all match, ``extra_any`` is an OR."""
    clauses: list[Json] = [
        _terms("product_id", (str(p) for p in flt.product_ids)),
        _terms("acl_groups", flt.groups),
        {"range": {"sensitivity": {"lte": flt.max_sensitivity}}},
    ]
    if flt.doc_types:
        clauses.append(_terms("doc_type", flt.doc_types))
    if flt.component_ids:
        clauses.append(_terms("component_ids", flt.component_ids))
    if flt.entity_ids:
        clauses.append(_terms("entity_ids", flt.entity_ids))
    if flt.updated_after is not None:
        clauses.append({"range": {"updated_at": {"gte": utc_iso(flt.updated_after)}}})
    clauses.extend({"term": {f"extra.{k}": v}} for k, v in flt.extra_equals)
    if flt.extra_any:
        clauses.append(
            {
                "bool": {
                    "should": [{"term": {f"extra.{k}": v}} for k, v in flt.extra_any],
                    "minimum_should_match": 1,
                }
            }
        )
    return clauses


def filter_query(flt: SearchFilter) -> Json:
    return {"bool": {"filter": filter_clauses(flt)}}


def document_query(product_id: uuid.UUID, document_id: uuid.UUID, *, not_version: str | None = None) -> Json:
    query: Json = {
        "bool": {
            "filter": [{"term": {"product_id": str(product_id)}}, {"term": {"document_id": str(document_id)}}]
        }
    }
    if not_version:
        query["bool"]["must_not"] = [{"term": {"doc_version": not_version}}]
    return query


def product_query(product_id: uuid.UUID) -> Json:
    return {"term": {"product_id": str(product_id)}}


# ---------------------------------------------------------------------------------------------- documents


def _vector(values: list[float]) -> list[float]:
    # 9 significant digits round-trip a float32 and keep a 1024-dim request about 40 % smaller than repr()
    return [float(format(v, ".9g")) for v in values]


def document(ec: EmbeddedChunk) -> Json:
    """One indexed document: the filter fields, both vectors, and the full payload (stored, never indexed)."""
    c = ec.chunk
    payload = build_payload(ec)
    doc: Json = {
        "chunk_id": str(c.chunk_id),
        "product_id": payload["product_id"],
        "document_id": payload["document_id"],
        "source_id": payload["source_id"],
        "doc_type": payload["doc_type"],
        "doc_version": payload["doc_version"],
        "acl_groups": payload["acl_groups"],
        "component_ids": payload["component_ids"],
        "entity_ids": payload["entity_ids"],
        "sensitivity": payload["sensitivity"],
        "updated_at": payload["updated_at"],
        # only strings can equal a filter value (same as the other stores); a number would match its text form
        "extra": {k: v for k in INDEXED_EXTRA_KEYS if isinstance(v := c.extra.get(k), str)},
        DENSE: _vector(ec.dense),
        PAYLOAD: payload,
    }
    terms = sparse_features(ec.sparse_indices, ec.sparse_values)
    if terms:
        doc[SPARSE] = terms
    return doc


def feature_name(index: int) -> str:
    return f"t{index}"


def sparse_features(indices: list[int], values: list[float]) -> dict[str, float]:
    """Term weights as ``rank_features`` entries: only positive weights are allowed, a repeated term keeps the largest."""
    merged: dict[str, float] = {}
    for i, v in zip(indices, values, strict=True):
        if v > 0:
            name = feature_name(i)
            merged[name] = max(merged.get(name, 0.0), float(v))
    return merged


def encode(value: object) -> bytes:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode()


def bulk_body(docs: list[Json]) -> bytes:
    """NDJSON for ``POST <index>/_bulk``: an ``index`` action keyed by chunk id, so a retry overwrites its own docs."""
    lines: list[bytes] = []
    for doc in docs:
        lines.append(encode({"index": {"_id": doc["chunk_id"]}}))
        lines.append(encode(doc))
    return b"\n".join(lines) + b"\n"


ACL_SCRIPT = (
    "ctx._source.acl_groups = params.groups; ctx._source.sensitivity = params.sensitivity; "
    "ctx._source.payload.acl_groups = params.groups; ctx._source.payload.sensitivity = params.sensitivity;"
)


def acl_update(product_id: uuid.UUID, document_id: uuid.UUID, groups: list[str], sensitivity: int) -> Json:
    """``_update_by_query`` body: the ACL fields and the stored payload change, the vectors are copied as they are."""
    return {
        "query": document_query(product_id, document_id),
        "script": {
            "lang": "painless",
            "source": ACL_SCRIPT,
            "params": {"groups": list(groups), "sensitivity": int(sensitivity)},
        },
    }


# ---------------------------------------------------------------------------------------------- queries


def knn_sizes(limit: int, ef: int) -> tuple[int, int]:
    """(hits wanted, candidates the graph search keeps): never fewer candidates than hits."""
    size = max(1, min(limit, MAX_WINDOW))
    return size, min(MAX_WINDOW, max(ef, size))


def sparse_search(indices: list[int], values: list[float], flt: Json, limit: int) -> Json | None:
    """Inner product of the query weights with the stored term weights, under the security filter.

    One ``rank_feature`` clause per term (linear, boosted by the query weight) so a document's score is the sum of
    ``query weight * stored weight`` over the terms it shares; ``minimum_should_match`` makes a query with no
    overlap return nothing instead of every filtered document."""
    weights: dict[int, float] = {}
    for i, v in zip(indices, values, strict=True):
        if v > 0:
            weights[i] = weights.get(i, 0.0) + float(v)
    if not weights:
        return None
    heaviest = sorted(weights.items(), key=lambda kv: (-kv[1], kv[0]))[:MAX_SPARSE_TERMS]
    should: list[Json] = [
        {"rank_feature": {"field": f"{SPARSE}.{feature_name(i)}", "linear": {}, "boost": w}}
        for i, w in heaviest
    ]
    return {
        "size": max(1, min(limit, MAX_WINDOW)),
        "track_total_hits": False,
        "_source": [PAYLOAD],
        "query": {"bool": {"filter": [flt], "should": should, "minimum_should_match": 1}},
    }


def find_search(flt: Json, limit: int) -> Json:
    """Filter only, newest first; the chunk id breaks ties so the order is stable (and equals the memory store's)."""
    return {
        "size": max(1, min(limit, MAX_WINDOW)),
        "track_total_hits": False,
        "_source": [PAYLOAD],
        "query": flt,
        "sort": [{"updated_at": "desc"}, {"chunk_id": "desc"}],
    }


def scan_search(batch: int, after: str | None) -> Json:
    body: Json = {
        "size": max(1, min(batch, MAX_WINDOW)),
        "track_total_hits": False,
        "_source": [PAYLOAD],
        "query": {"match_all": {}},
        "sort": [{"chunk_id": "asc"}],
    }
    if after is not None:
        body["search_after"] = [after]
    return body


# ---------------------------------------------------------------------------------------------- mapping


def _keyword() -> Json:
    return {"type": "keyword", "ignore_above": KEYWORD_IGNORE_ABOVE}


def index_body(
    dialect: Dialect, *, dim: int, m: int, ef_construction: int, shards: int | None, replicas: int | None
) -> Json:
    """The index: strict mapping (a typo in a field name fails loudly instead of creating a field), keyword fields
    for every filter, ``payload`` kept only in ``_source``, a dense vector and a ``rank_features`` field."""
    settings: Json = dialect.index_settings()
    if shards is not None:
        settings["number_of_shards"] = shards
    if replicas is not None:
        settings["number_of_replicas"] = replicas
    properties: Json = {
        **dict.fromkeys(
            (
                "chunk_id",
                "product_id",
                "document_id",
                "source_id",
                "doc_type",
                "doc_version",
                "acl_groups",
                "component_ids",
                "entity_ids",
            ),
            _keyword(),
        ),
        "sensitivity": {"type": "integer"},
        # nanosecond precision: a microsecond-resolution ``updated_after`` must not round a document into the range
        "updated_at": {"type": "date_nanos"},
        "extra": {
            "type": "object",
            "dynamic": "strict",
            "properties": dict.fromkeys(INDEXED_EXTRA_KEYS, _keyword()),
        },
        DENSE: dialect.vector_field(dim, m, ef_construction),
        # term weights: the sub-fields are the term indexes (``t<index>``), created by the data, not the mapping
        SPARSE: {"type": "rank_features"},
        PAYLOAD: {"type": "object", "enabled": False},
    }
    return {"settings": {"index": settings}, "mappings": {"dynamic": "strict", "properties": properties}}


# ---------------------------------------------------------------------------------------------- responses


def _obj(value: object) -> Json:
    return value if isinstance(value, dict) else {}


def _list(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


def _num(value: object, default: float = 0.0) -> float:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else default


def cosine_from_score(score: float) -> float:
    """Both engines score cosine similarity as ``(1 + cos) / 2`` (so a score is never negative); the retriever works
    on the cosine itself, like the other stores, so convert back."""
    return max(-1.0, min(1.0, 2.0 * score - 1.0))


def parse_hits(body: object, convert: Callable[[float], float] | None = None) -> list[Hit]:
    out: list[Hit] = []
    for raw in _list(_obj(_obj(body).get("hits")).get("hits")):
        hit = _obj(raw)
        score = _num(hit.get("_score"))
        payload = _obj(_obj(hit.get("_source")).get(PAYLOAD))
        out.append(Hit(uuid.UUID(str(hit["_id"])), convert(score) if convert else score, payload))
    return out


def last_sort_value(body: object) -> str | None:
    hits = _list(_obj(_obj(body).get("hits")).get("hits"))
    sort = _list(_obj(hits[-1]).get("sort")) if hits else []
    return str(sort[0]) if sort else None


def parse_count(body: object) -> int:
    return int(_num(_obj(body).get("count")))


@dataclass(frozen=True)
class ServerInfo:
    number: tuple[int, ...]
    distribution: str  # "opensearch" for OpenSearch; Elasticsearch does not send the field

    @property
    def display(self) -> str:
        version = ".".join(map(str, self.number))
        return f"OpenSearch {version}" if self.distribution == "opensearch" else f"Elasticsearch {version}"


def parse_server_info(body: object) -> ServerInfo:
    version = _obj(_obj(body).get("version"))
    number = tuple(int(p) for p in re.findall(r"\d+", str(version.get("number", "")))[:3])
    if not number:
        raise ProviderError(
            "the server's root document has no version.number: this is not Elasticsearch or OpenSearch"
        )
    return ServerInfo(number=number, distribution=str(version.get("distribution", "")).lower())


def error_summary(body: object, limit: int = 400) -> str:
    """``type: reason`` of an engine error, from its deepest root cause; never the request."""
    err = _obj(body).get("error")
    if isinstance(err, str):
        text = err
    else:
        causes = _list(_obj(err).get("root_cause"))
        source = _obj(causes[0]) if causes else _obj(err)
        text = f"{source.get('type', 'error')}: {source.get('reason', '')}".strip()
    return text[:limit]


def error_type(body: object) -> str:
    err = _obj(_obj(body).get("error"))
    return str(err.get("type", ""))


@dataclass(frozen=True)
class BulkFailure:
    doc_id: str
    status: int
    reason: str


def bulk_failures(body: object) -> list[BulkFailure]:
    """Per-item failures of a ``_bulk`` response: the request is a 200 even when some documents were rejected."""
    root = _obj(body)
    if not root.get("errors"):
        return []
    out: list[BulkFailure] = []
    for raw in _list(root.get("items")):
        item = _obj(_obj(raw).get("index"))
        status = int(_num(item.get("status"), 500))
        if status >= 300:
            err = _obj(item.get("error"))
            reason = f"{err.get('type', 'error')}: {err.get('reason', '')}"
            cause = _obj(err.get("caused_by"))
            if cause.get("reason") and cause.get("reason") != err.get("reason"):
                reason += f" ({cause['reason']})"  # OpenSearch keeps the actual problem one level down
            out.append(BulkFailure(str(item.get("_id", "")), status, reason[:400]))
    return out


@dataclass(frozen=True)
class ByQueryResult:
    conflicts: int
    failures: list[str]


def parse_by_query(body: object) -> ByQueryResult:
    root = _obj(body)
    failures = [error_summary({"error": _obj(f).get("cause")}) for f in _list(root.get("failures"))]
    return ByQueryResult(conflicts=int(_num(root.get("version_conflicts"))), failures=failures)


def alias_targets(body: object) -> list[str]:
    return sorted(_obj(body))


def mapped_dim(body: object, index: str, dialect: Dialect) -> int | None:
    props = _obj(_obj(_obj(_obj(body).get(index)).get("mappings")).get("properties"))
    return dialect.dense_dim(_obj(props.get(DENSE)))


# ---------------------------------------------------------------------------------------------- dialects


class Dialect(ABC):
    """What differs between the engines. One instance per store (it reads the engine-specific ``vector_options``)."""

    label: ClassVar[str]  # "Elasticsearch" / "OpenSearch"
    backend: ClassVar[str]  # the AEGIS_KB_VECTOR_BACKEND value
    min_version: ClassVar[tuple[int, int]]
    option_keys: ClassVar[tuple[str, ...]] = ()  # vector_options keys only this engine knows
    why_min: ClassVar[str]  # what the minimum version is needed for
    wrong_engine_hint: ClassVar[str]

    def __init__(self, options: Mapping[str, Any] | None = None) -> None:
        self.options = dict(options or {})

    @abstractmethod
    def is_this_engine(self, info: ServerInfo) -> bool: ...

    @abstractmethod
    def authorization(self, api_key: str) -> str: ...

    @abstractmethod
    def index_settings(self) -> Json: ...

    @abstractmethod
    def vector_field(self, dim: int, m: int, ef_construction: int) -> Json: ...

    @abstractmethod
    def dense_search(self, vector: list[float], flt: Json, limit: int, ef: int) -> Json: ...

    @abstractmethod
    def dense_dim(self, field: Json) -> int | None: ...

    def check_server(self, info: ServerInfo) -> None:
        if not self.is_this_engine(info):
            raise ProviderError(
                f"the server at AEGIS_KB_VECTOR_URL is {info.display}, not {self.label}: {self.wrong_engine_hint}"
            )
        if info.number[:2] < self.min_version:
            need = ".".join(map(str, self.min_version))
            raise ProviderError(
                f"{info.display} is too old: the {self.backend} store needs {self.label} {need} or newer ({self.why_min})"
            )


class ElasticDialect(Dialect):
    label = "Elasticsearch"
    backend = "elasticsearch"
    min_version = (8, 11)
    why_min = "dense_vector HNSW index options and the kNN search"
    wrong_engine_hint = "set AEGIS_KB_VECTOR_BACKEND=opensearch"
    option_keys = ("index_type",)
    _INDEX_TYPES = ("hnsw", "int8_hnsw")

    def __init__(self, options: Mapping[str, Any] | None = None) -> None:
        super().__init__(options)
        self.index_type = str(self.options.get("index_type", "hnsw"))
        if self.index_type not in self._INDEX_TYPES:
            raise ProviderError(
                f"vector_options index_type {self.index_type!r} must be one of {', '.join(self._INDEX_TYPES)} "
                "(int8_hnsw quantises vectors to one byte per dimension: about 4x less memory, slightly lower recall)"
            )

    def is_this_engine(self, info: ServerInfo) -> bool:
        return info.distribution != "opensearch"

    def authorization(self, api_key: str) -> str:
        return f"ApiKey {api_key}"

    def index_settings(self) -> Json:
        return {}

    def vector_field(self, dim: int, m: int, ef_construction: int) -> Json:
        return {
            "type": "dense_vector",
            "dims": dim,
            "index": True,
            "similarity": "cosine",
            "index_options": {"type": self.index_type, "m": m, "ef_construction": ef_construction},
        }

    def dense_search(self, vector: list[float], flt: Json, limit: int, ef: int) -> Json:
        size, candidates = knn_sizes(limit, ef)
        # the filter sits inside the kNN clause: it is applied during the graph walk (pre-filter), so a selective
        # filter still returns ``size`` hits instead of the few of the top candidates that happen to pass it
        return {
            "size": size,
            "track_total_hits": False,
            "_source": [PAYLOAD],
            "knn": {
                "field": DENSE,
                "query_vector": vector,
                "k": size,
                "num_candidates": candidates,
                "filter": flt,
            },
        }

    def dense_dim(self, field: Json) -> int | None:
        dims = field.get("dims")
        return int(dims) if isinstance(dims, int) else None


class OpenSearchDialect(Dialect):
    label = "OpenSearch"
    backend = "opensearch"
    min_version = (2, 11)
    why_min = "the k-NN plugin's Lucene engine with filtered search"
    wrong_engine_hint = (
        "set AEGIS_KB_VECTOR_BACKEND=elasticsearch (Amazon OpenSearch Service must not run in "
        "Elasticsearch-compatibility mode)"
    )

    def is_this_engine(self, info: ServerInfo) -> bool:
        return info.distribution == "opensearch"

    def authorization(self, api_key: str) -> str:
        return f"Bearer {api_key}"

    def index_settings(self) -> Json:
        return {"knn": True}

    def vector_field(self, dim: int, m: int, ef_construction: int) -> Json:
        # the Lucene engine (not faiss/nmslib) is the one that runs a kNN filter inside the graph search
        return {
            "type": "knn_vector",
            "dimension": dim,
            "method": {
                "name": "hnsw",
                "engine": "lucene",
                "space_type": "cosinesimil",
                "parameters": {"m": m, "ef_construction": ef_construction},
            },
        }

    def dense_search(self, vector: list[float], flt: Json, limit: int, ef: int) -> Json:
        size, candidates = knn_sizes(limit, ef)
        # the Lucene engine has no query-time ef_search: it explores as many candidates as ``k`` asks for, so ``k`` is
        # the candidate count and ``size`` trims the merged result
        return {
            "size": size,
            "track_total_hits": False,
            "_source": [PAYLOAD],
            "query": {"knn": {DENSE: {"vector": vector, "k": candidates, "filter": flt}}},
        }

    def dense_dim(self, field: Json) -> int | None:
        dim = field.get("dimension")
        return int(dim) if isinstance(dim, int) else None
