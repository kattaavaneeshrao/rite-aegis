"""PostgreSQL tables for knowledge metadata (schema `ai` by default, TRD 14.1).

Chunks and vectors are *not* here: they live in the vector store. PostgreSQL holds what must be
relational and transactional: sources, documents (hashes, ACLs, status, tombstones), sync runs,
the embedding cache and idempotency keys. The migration in ``migrations/versions`` is
hand-written (RLS, grants, functions); a test compares it to this metadata so they cannot drift.
"""

from __future__ import annotations

import os
import re

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

from aegis_kb.config import ENV_PREFIX

_SCHEMA_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


def check_schema(name: str) -> str:
    """A plain PostgreSQL identifier (lower-case letters, digits, _; at most 63; not pg_*): it goes into SQL."""
    if not _SCHEMA_NAME.fullmatch(name) or name.startswith("pg_"):
        raise ValueError(
            f"{ENV_PREFIX}DB_SCHEMA {name!r} must be lower-case letters, digits and _ "
            "(at most 63, starting with a letter or _, not pg_)"
        )
    return name


# The schema the metadata tables, their version table and the queue functions live in. Read from the process
# environment when this module is first imported (the tables are defined once), so set it there, not only in a
# .env file: Settings checks that the two agree. Several environments can then share one database
# (e.g. aegis_dev_kb, aegis_sit_kb).
SCHEMA = check_schema(os.environ.get(f"{ENV_PREFIX}DB_SCHEMA") or "ai")
metadata = sa.MetaData(schema=SCHEMA)

kb_source = sa.Table(
    "kb_source",
    metadata,
    sa.Column("source_id", pg.UUID(as_uuid=True), primary_key=True),
    sa.Column("product_id", pg.UUID(as_uuid=True), nullable=False),
    sa.Column("connector_id", pg.UUID(as_uuid=True)),  # catalog.connector_instance once aegis-api owns it
    sa.Column("name", sa.Text, nullable=False),
    sa.Column("kind", sa.Text, nullable=False),
    sa.Column("config", pg.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
    sa.Column(
        "default_acl_groups", pg.ARRAY(sa.Text), nullable=False, server_default=sa.text("'{}'::text[]")
    ),
    sa.Column("sensitivity", sa.SmallInteger, nullable=False, server_default=sa.text("1")),
    sa.Column("cursor", pg.JSONB),
    sa.Column("status", sa.Text, nullable=False, server_default=sa.text("'active'")),
    sa.Column("last_sync_at", sa.TIMESTAMP(timezone=True)),
    sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.text("now()")),
    sa.Column("updated_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.text("now()")),
    sa.Column("deleted_at", sa.TIMESTAMP(timezone=True)),
    sa.CheckConstraint("sensitivity BETWEEN 1 AND 3", name="kb_source_sensitivity_ck"),
    sa.CheckConstraint("status IN ('active', 'paused')", name="kb_source_status_ck"),
    sa.Index(
        "kb_source_name_uq",
        "product_id",
        "name",
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    ),
)

kb_document = sa.Table(
    "kb_document",
    metadata,
    sa.Column("document_id", pg.UUID(as_uuid=True), primary_key=True),
    sa.Column("product_id", pg.UUID(as_uuid=True), nullable=False),
    sa.Column(
        "source_id", pg.UUID(as_uuid=True), sa.ForeignKey(f"{SCHEMA}.kb_source.source_id"), nullable=False
    ),
    sa.Column("external_ref", sa.Text, nullable=False),
    sa.Column("doc_type", sa.Text, nullable=False),
    sa.Column("title", sa.Text),
    sa.Column("url", sa.Text),
    sa.Column("content_sha", pg.BYTEA),
    sa.Column("source_revision", sa.Text),
    sa.Column("version", sa.Text),
    sa.Column("acl_groups", pg.ARRAY(sa.Text), nullable=False),
    sa.Column("sensitivity", sa.SmallInteger, nullable=False, server_default=sa.text("1")),
    sa.Column("status", sa.Text, nullable=False),
    sa.Column("quarantine_reason", sa.Text),
    sa.Column("pipeline_fingerprint", sa.Text),
    sa.Column("chunk_count", sa.Integer, nullable=False, server_default=sa.text("0")),
    sa.Column("embed_model", sa.Text),
    sa.Column("embed_version", sa.Integer),
    sa.Column("redaction_version", sa.Text),
    sa.Column("attempts", sa.Integer, nullable=False, server_default=sa.text("0")),
    sa.Column("last_error", sa.Text),
    sa.Column("metadata", pg.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
    sa.Column("indexed_at", sa.TIMESTAMP(timezone=True)),
    sa.Column("updated_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.text("now()")),
    sa.Column("deleted_at", sa.TIMESTAMP(timezone=True)),
    sa.UniqueConstraint("source_id", "external_ref", name="kb_document_ref_uq"),
    sa.CheckConstraint(
        "status IN ('indexed', 'quarantined', 'failed', 'dead', 'deleted')", name="kb_document_status_ck"
    ),
    sa.Index("kb_document_product_status_ix", "product_id", "status"),
    sa.Index("kb_document_source_status_ix", "source_id", "status"),
    sa.Index("kb_document_listing_ix", "product_id", sa.text("updated_at DESC"), sa.text("document_id DESC")),
)

kb_sync_run = sa.Table(
    "kb_sync_run",
    metadata,
    sa.Column("run_id", pg.UUID(as_uuid=True), primary_key=True),
    sa.Column("product_id", pg.UUID(as_uuid=True), nullable=False),
    sa.Column(
        "source_id", pg.UUID(as_uuid=True), sa.ForeignKey(f"{SCHEMA}.kb_source.source_id"), nullable=False
    ),
    sa.Column("status", sa.Text, nullable=False),
    sa.Column("trigger", sa.Text, nullable=False),
    sa.Column("requested_by", sa.Text),
    sa.Column("full_resync", sa.Boolean, nullable=False, server_default=sa.text("false")),
    sa.Column("counters", pg.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
    sa.Column("error", sa.Text),
    sa.Column("attempts", sa.Integer, nullable=False, server_default=sa.text("0")),
    sa.Column("worker_id", sa.Text),
    sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.text("now()")),
    sa.Column("started_at", sa.TIMESTAMP(timezone=True)),
    sa.Column("heartbeat_at", sa.TIMESTAMP(timezone=True)),
    sa.Column("finished_at", sa.TIMESTAMP(timezone=True)),
    sa.CheckConstraint(
        "status IN ('queued', 'running', 'succeeded', 'failed', 'cancelled')", name="kb_sync_run_status_ck"
    ),
    sa.Index("kb_sync_run_queue_ix", "status", "created_at"),
    sa.Index("kb_sync_run_source_ix", "source_id", sa.text("created_at DESC")),
    # at most one queued-or-running run per source: webhooks and API calls coalesce
    sa.Index(
        "kb_sync_run_active_uq",
        "source_id",
        unique=True,
        postgresql_where=sa.text("status IN ('queued', 'running')"),
    ),
)

kb_embedding_cache = sa.Table(
    "kb_embedding_cache",
    metadata,
    sa.Column("model", sa.Text, primary_key=True),
    sa.Column("version", sa.Integer, primary_key=True),
    sa.Column("content_sha", pg.BYTEA, primary_key=True),
    sa.Column("vector", pg.BYTEA, nullable=False),  # float16, little endian
    sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.text("now()")),
)

kb_idempotency = sa.Table(
    "kb_idempotency",
    metadata,
    sa.Column("scope", sa.Text, primary_key=True),  # "<subject>:<METHOD path>"
    sa.Column("key", sa.Text, primary_key=True),
    sa.Column("request_sha", sa.Text, nullable=False),
    sa.Column("status_code", sa.Integer, nullable=False),
    sa.Column("response", pg.JSONB),
    sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.text("now()")),
)
