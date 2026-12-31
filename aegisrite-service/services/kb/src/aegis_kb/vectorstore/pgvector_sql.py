"""SQL for the pgvector store: identifier rules, DDL, and the translation of a SearchFilter.

Everything that reaches a statement as *text* is either a constant of this module or an identifier that
went through :func:`check_identifier` and :func:`quote`: schema and table names come from environment
variables, so they must never be an injection path. Every *value* (ids, groups, vectors, the filter) goes
through bound parameters; the statements here contain no value at all.
"""

# the statements are assembled from validated, quoted identifiers and constants (see the module docstring)
# ruff: noqa: S608

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime
from typing import Any

from aegis_kb.errors import ProviderError
from aegis_kb.vectorstore.base import INDEXED_EXTRA_KEYS, SearchFilter

_IDENT = re.compile(r"^[a-z_][a-z0-9_]{0,40}$")
_PG_IDENT_MAX = 63  # PostgreSQL truncates longer identifiers silently, which would alias two generations

# halfvec HNSW indexes stop at 4000 dimensions and sparsevec indexes at 1000 non-zero elements (pgvector 0.8)
MAX_DENSE_DIM = 4000
MAX_SPARSE_NNZ = 1000
# sparsevec's largest dimension. The keyword encoder hashes terms into 32 bits, which does not fit, so a term
# index is folded into this range (collisions over a realistic vocabulary are rare and only blur two terms).
SPARSE_DIM = 1_000_000_000

# the scalar columns that mirror what a SearchFilter reads, so filters are plain indexed predicates
EXTRA_COLUMNS = {key: f"x_{key}" for key in INDEXED_EXTRA_KEYS}

# the columns an upsert writes, in order; ``payload`` is the full build_payload() document
_VALUE_COLUMNS = (
    "product_id",
    "document_id",
    "doc_type",
    "acl_groups",
    "sensitivity",
    "updated_at",
    "component_ids",
    "entity_ids",
    *EXTRA_COLUMNS.values(),
    "payload",
    "embedding",
    "sparse",
)
_CASTS = {
    "acl_groups": "text[]",
    "component_ids": "text[]",
    "entity_ids": "text[]",
    "payload": "jsonb",
    "embedding": "halfvec",
    "sparse": "sparsevec",
}


def check_identifier(value: str, setting: str) -> str:
    if not _IDENT.fullmatch(value):
        raise ProviderError(
            f"{setting} {value!r} is not a usable name: use lower-case letters, digits and underscores, "
            "starting with a letter or underscore, at most 41 characters"
        )
    return value


def quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def qualified(schema: str, name: str) -> str:
    return f"{quote(schema)}.{quote(name)}"


def fit(name: str) -> str:
    """Shorten an over-long identifier deterministically (a hash of the full name keeps it unique)."""
    if len(name) <= _PG_IDENT_MAX:
        return name
    return f"{name[: _PG_IDENT_MAX - 9]}_{hashlib.sha1(name.encode(), usedforsecurity=False).hexdigest()[:8]}"


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


def physical_name(table: str, model: str, version: int) -> str:
    """The same shape as the Qdrant collection name, with underscores: ``kb_chunks__baai_bge_m3_v2``."""
    return fit(f"{table}__{slug(model)}_v{version}")


def generation_table(table: str, name: str) -> str:
    """A caller-chosen generation name as a table name that always starts with ``<table>__``.

    The prefix is what stops ``drop_generation`` from ever touching a table that is not one of ours, and the
    function is idempotent so a handle's own ``generation`` can be passed back in."""
    cleaned = re.sub(r"[^a-z0-9_]+", "_", name.lower())
    prefix = f"{table}__"
    return fit(cleaned if cleaned.startswith(prefix) else prefix + cleaned)


def index_name(table: str, suffix: str) -> str:
    return fit(f"{table}_{suffix}")


# ---------------------------------------------------------------------------------------------- vectors


def vector_literal(values: list[float]) -> str:
    return "[" + ",".join(format(float(v), ".9g") for v in values) + "]"


def sparse_literal(indices: list[int], values: list[float]) -> str | None:
    """pgvector text form ``{index:value,...}/dim``, or None when there is no term (stored as NULL)."""
    merged: dict[int, float] = {}
    for i, v in zip(indices, values, strict=True):
        key = i % SPARSE_DIM + 1  # sparsevec indexes are 1-based
        if v > 0:
            merged[key] = max(merged.get(key, 0.0), float(v))
    if not merged:
        return None
    items = list(merged.items())
    if len(items) > MAX_SPARSE_NNZ:  # the HNSW index refuses more: keep the heaviest terms
        items = sorted(items, key=lambda kv: (-kv[1], kv[0]))[:MAX_SPARSE_NNZ]
    body = ",".join(f"{k}:{format(v, '.9g')}" for k, v in sorted(items))
    return f"{{{body}}}/{SPARSE_DIM}"


# ---------------------------------------------------------------------------------------------- filters


def _utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def filter_sql(flt: SearchFilter) -> tuple[str, dict[str, Any]]:
    """The WHERE conditions (as one string) and their parameters. Same meaning as ``memory.matches``."""
    params: dict[str, Any] = {
        "f_products": sorted(flt.product_ids, key=str),
        "f_groups": sorted(flt.groups),
        "f_sens": flt.max_sensitivity,
    }
    where = [
        "product_id = ANY(CAST(:f_products AS uuid[]))",
        "acl_groups && CAST(:f_groups AS text[])",
        "sensitivity <= :f_sens",
    ]
    if flt.doc_types:
        where.append("doc_type = ANY(CAST(:f_doc_types AS text[]))")
        params["f_doc_types"] = sorted(flt.doc_types)
    if flt.component_ids:
        where.append("component_ids && CAST(:f_components AS text[])")
        params["f_components"] = sorted(flt.component_ids)
    if flt.entity_ids:
        where.append("entity_ids && CAST(:f_entities AS text[])")
        params["f_entities"] = sorted(flt.entity_ids)
    if flt.updated_after is not None:
        where.append("updated_at >= :f_after")
        params["f_after"] = _utc(flt.updated_after)
    for n, (key, value) in enumerate(flt.extra_equals):
        where.append(f"{quote(_extra_column(key))} = :f_eq{n}")
        params[f"f_eq{n}"] = value
    if flt.extra_any:
        alts = []
        for n, (key, value) in enumerate(flt.extra_any):
            alts.append(f"{quote(_extra_column(key))} = :f_any{n}")
            params[f"f_any{n}"] = value
        where.append("(" + " OR ".join(alts) + ")")
    return " AND ".join(where), params


def _extra_column(key: str) -> str:
    try:
        return EXTRA_COLUMNS[key]
    except KeyError:
        raise ValueError(f"extra key {key!r} is not indexed") from None


# ---------------------------------------------------------------------------------------------- DDL


def create_pointer_sql(pointer: str) -> str:
    return (
        f"CREATE TABLE IF NOT EXISTS {pointer} ("
        "singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton), "
        "generation text NOT NULL, "
        "activated_at timestamptz NOT NULL DEFAULT now())"
    )


def create_table_statements(schema: str, table: str, dim: int, m: int, ef_construction: int) -> list[str]:
    """The generation table and its indexes. Never ``IF NOT EXISTS``: the caller checked, under a lock."""
    t = qualified(schema, table)
    extra_cols = ", ".join(f"{quote(c)} text" for c in EXTRA_COLUMNS.values())
    stmts = [
        f"CREATE TABLE {t} ("
        "chunk_id uuid PRIMARY KEY, "
        "product_id uuid NOT NULL, "
        "document_id uuid NOT NULL, "
        "doc_type text NOT NULL, "
        "acl_groups text[] NOT NULL, "
        "sensitivity smallint NOT NULL, "
        "updated_at timestamptz NOT NULL, "
        "component_ids text[] NOT NULL DEFAULT '{}', "
        "entity_ids text[] NOT NULL DEFAULT '{}', "
        f"{extra_cols}, "
        "payload jsonb NOT NULL, "
        f"embedding halfvec({int(dim)}) NOT NULL, "
        f"sparse sparsevec({SPARSE_DIM}))",
        f"CREATE INDEX {quote(index_name(table, 'dense'))} ON {t} USING hnsw (embedding halfvec_cosine_ops) "
        f"WITH (m = {int(m)}, ef_construction = {int(ef_construction)})",
        f"CREATE INDEX {quote(index_name(table, 'sparse'))} ON {t} USING hnsw (sparse sparsevec_ip_ops) "
        f"WITH (m = {int(m)}, ef_construction = {int(ef_construction)})",
        f"CREATE INDEX {quote(index_name(table, 'doc'))} ON {t} (product_id, document_id)",
        f"CREATE INDEX {quote(index_name(table, 'acl'))} ON {t} USING gin (acl_groups)",
        f"CREATE INDEX {quote(index_name(table, 'components'))} ON {t} USING gin (component_ids)",
        f"CREATE INDEX {quote(index_name(table, 'entities'))} ON {t} USING gin (entity_ids)",
        f"CREATE INDEX {quote(index_name(table, 'updated'))} ON {t} (updated_at DESC)",
    ]
    for column in EXTRA_COLUMNS.values():
        stmts.append(
            f"CREATE INDEX {quote(index_name(table, column))} ON {t} ({quote(column)}) "
            f"WHERE {quote(column)} IS NOT NULL"
        )
    return stmts


# ---------------------------------------------------------------------------------------------- DML


def upsert_sql(table_q: str) -> str:
    cols = ", ".join(["chunk_id", *(quote(c) for c in _VALUE_COLUMNS)])
    values = ", ".join(
        [":chunk_id", *(f"CAST(:{c} AS {_CASTS[c]})" if c in _CASTS else f":{c}" for c in _VALUE_COLUMNS)]
    )
    updates = ", ".join(f"{quote(c)} = EXCLUDED.{quote(c)}" for c in _VALUE_COLUMNS)
    # the WHERE keeps a chunk id that collides across products from overwriting the other tenant's row
    return (
        f"INSERT INTO {table_q} ({cols}) VALUES ({values}) ON CONFLICT (chunk_id) DO UPDATE SET {updates} "
        f"WHERE {table_q}.product_id = EXCLUDED.product_id"
    )


def dense_sql(table_q: str, where: str) -> str:
    # The inner query is what uses the HNSW index; with relaxed_order the rows it returns are only roughly
    # ordered, so the outer query sorts them again (pgvector's documented recipe for iterative scans).
    return (
        f"WITH nearest AS MATERIALIZED (SELECT chunk_id, payload, embedding <=> CAST(:q AS halfvec) AS dist "
        f"FROM {table_q} WHERE {where} ORDER BY embedding <=> CAST(:q AS halfvec) LIMIT :n) "
        "SELECT chunk_id, payload, 1 - dist AS score FROM nearest ORDER BY dist, chunk_id"
    )


def sparse_sql(table_q: str, where: str) -> str:
    # <#> is the *negative* inner product; a chunk that shares no term with the query scores 0 and is not a
    # hit, so the overlap condition sits inside the scan (iterative scans then keep looking for real matches).
    return (
        f"WITH nearest AS MATERIALIZED (SELECT chunk_id, payload, sparse <#> CAST(:q AS sparsevec) AS ip "
        f"FROM {table_q} WHERE sparse IS NOT NULL AND {where} AND sparse <#> CAST(:q AS sparsevec) < 0 "
        "ORDER BY sparse <#> CAST(:q AS sparsevec) LIMIT :n) "
        "SELECT chunk_id, payload, -ip AS score FROM nearest ORDER BY ip, chunk_id"
    )


def create_schema_sql(schema: str) -> str:
    return f"CREATE SCHEMA {quote(schema)}"


def drop_table_sql(table_q: str) -> str:
    return f"DROP TABLE IF EXISTS {table_q}"


def active_table_sql(pointer: str, *, lock: bool = False) -> str:
    # FOR SHARE conflicts with a concurrent activation's UPDATE, so a check and a drop cannot race it
    return f"SELECT generation FROM {pointer}" + (" FOR SHARE" if lock else "")


def seed_pointer_sql(pointer: str) -> str:
    return f"INSERT INTO {pointer} (singleton, generation) VALUES (true, :g) ON CONFLICT DO NOTHING"


def activate_sql(pointer: str) -> str:
    return (
        f"INSERT INTO {pointer} (singleton, generation) VALUES (true, :g) "
        "ON CONFLICT (singleton) DO UPDATE SET generation = EXCLUDED.generation, activated_at = now()"
    )


def delete_stale_sql(table_q: str) -> str:
    return (
        f"DELETE FROM {table_q} WHERE product_id = :p AND document_id = :d "
        "AND payload->>'doc_version' IS DISTINCT FROM :v"
    )


def delete_document_sql(table_q: str) -> str:
    return f"DELETE FROM {table_q} WHERE product_id = :p AND document_id = :d"


def delete_product_sql(table_q: str) -> str:
    return f"DELETE FROM {table_q} WHERE product_id = :p"


def set_acl_sql(table_q: str) -> str:
    # the columns the filters read and the payload that hits return change together; vectors are not touched
    return (
        f"UPDATE {table_q} SET acl_groups = CAST(:g AS text[]), sensitivity = CAST(:s AS smallint), "
        "payload = jsonb_set(jsonb_set(payload, '{acl_groups}', to_jsonb(CAST(:g AS text[]))), "
        "'{sensitivity}', to_jsonb(CAST(:s AS smallint))) "
        "WHERE product_id = :p AND document_id = :d"
    )


def find_sql(table_q: str, where: str) -> str:
    return f"SELECT chunk_id, payload FROM {table_q} WHERE {where} ORDER BY updated_at DESC, chunk_id DESC LIMIT :n"


def count_sql(table_q: str, *, one_product: bool) -> str:
    return f"SELECT count(*) FROM {table_q}" + (" WHERE product_id = :p" if one_product else "")


def scan_sql(table_q: str) -> str:
    return f"SELECT chunk_id, payload FROM {table_q} WHERE chunk_id > :last ORDER BY chunk_id LIMIT :n"
