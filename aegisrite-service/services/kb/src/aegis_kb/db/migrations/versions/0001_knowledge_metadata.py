"""knowledge metadata: sources, documents, sync runs, embedding cache, idempotency

Revision ID: 0001
Revises:
Create Date: 2026-10-11

Expand-only. Row-level security on every product-owned table; two SECURITY DEFINER functions are
the only cross-product operations (workers finding queued work).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg
from sqlalchemy.schema import CreateSchema

from aegis_kb.db.tables import SCHEMA

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

S = SCHEMA  # "ai" unless AEGIS_KB_DB_SCHEMA names another
# `# nosemgrep` below: the f-strings put in only identifiers (S, which check_schema() limits to
# [a-z_][a-z0-9_]{0,62} and never pg_*, and table names from this file) and fixed SQL. PostgreSQL
# can't take an identifier as a bound parameter, so the SQL is composed here; no input reaches it.
NOW = sa.text("now()")
PRODUCT_SCOPE = "product_id = ANY (nullif(current_setting('aegis.product_ids', true), '')::uuid[])"


def upgrade() -> None:
    op.execute(CreateSchema(S, if_not_exists=True))

    op.create_table(
        "kb_source",
        sa.Column("source_id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("product_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("connector_id", pg.UUID(as_uuid=True)),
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
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW),
        sa.Column("updated_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW),
        sa.Column("deleted_at", sa.TIMESTAMP(timezone=True)),
        sa.CheckConstraint("sensitivity BETWEEN 1 AND 3", name="kb_source_sensitivity_ck"),
        sa.CheckConstraint("status IN ('active', 'paused')", name="kb_source_status_ck"),
        schema=S,
    )
    op.create_index(
        "kb_source_name_uq",
        "kb_source",
        ["product_id", "name"],
        unique=True,
        schema=S,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )

    op.create_table(
        "kb_document",
        sa.Column("document_id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("product_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "source_id", pg.UUID(as_uuid=True), sa.ForeignKey(f"{S}.kb_source.source_id"), nullable=False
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
        sa.Column("updated_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW),
        sa.Column("deleted_at", sa.TIMESTAMP(timezone=True)),
        sa.UniqueConstraint("source_id", "external_ref", name="kb_document_ref_uq"),
        sa.CheckConstraint(
            "status IN ('indexed', 'quarantined', 'failed', 'dead', 'deleted')", name="kb_document_status_ck"
        ),
        schema=S,
    )
    op.create_index("kb_document_product_status_ix", "kb_document", ["product_id", "status"], schema=S)
    op.create_index("kb_document_source_status_ix", "kb_document", ["source_id", "status"], schema=S)
    op.create_index(
        "kb_document_listing_ix",
        "kb_document",
        ["product_id", sa.text("updated_at DESC"), sa.text("document_id DESC")],
        schema=S,
    )

    op.create_table(
        "kb_sync_run",
        sa.Column("run_id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("product_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "source_id", pg.UUID(as_uuid=True), sa.ForeignKey(f"{S}.kb_source.source_id"), nullable=False
        ),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("trigger", sa.Text, nullable=False),
        sa.Column("requested_by", sa.Text),
        sa.Column("full_resync", sa.Boolean, nullable=False, server_default=sa.text("false")),
        sa.Column("counters", pg.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("error", sa.Text),
        sa.Column("attempts", sa.Integer, nullable=False, server_default=sa.text("0")),
        sa.Column("worker_id", sa.Text),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW),
        sa.Column("started_at", sa.TIMESTAMP(timezone=True)),
        sa.Column("heartbeat_at", sa.TIMESTAMP(timezone=True)),
        sa.Column("finished_at", sa.TIMESTAMP(timezone=True)),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'succeeded', 'failed', 'cancelled')",
            name="kb_sync_run_status_ck",
        ),
        schema=S,
    )
    op.create_index("kb_sync_run_queue_ix", "kb_sync_run", ["status", "created_at"], schema=S)
    op.create_index(
        "kb_sync_run_source_ix", "kb_sync_run", ["source_id", sa.text("created_at DESC")], schema=S
    )
    op.create_index(
        "kb_sync_run_active_uq",
        "kb_sync_run",
        ["source_id"],
        unique=True,
        schema=S,
        postgresql_where=sa.text("status IN ('queued', 'running')"),
    )

    op.create_table(
        "kb_embedding_cache",
        sa.Column("model", sa.Text, primary_key=True),
        sa.Column("version", sa.Integer, primary_key=True),
        sa.Column("content_sha", pg.BYTEA, primary_key=True),
        sa.Column("vector", pg.BYTEA, nullable=False),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW),
        schema=S,
    )

    op.create_table(
        "kb_idempotency",
        sa.Column("scope", sa.Text, primary_key=True),
        sa.Column("key", sa.Text, primary_key=True),
        sa.Column("request_sha", sa.Text, nullable=False),
        sa.Column("status_code", sa.Integer, nullable=False),
        sa.Column("response", pg.JSONB),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW),
        schema=S,
    )

    # --- row-level security: a second wall behind the application's product check ------------
    for table in ("kb_source", "kb_document", "kb_sync_run"):
        op.execute(f"ALTER TABLE {S}.{table} ENABLE ROW LEVEL SECURITY")  # nosemgrep
        op.execute(f"CREATE POLICY product_scope ON {S}.{table} USING ({PRODUCT_SCOPE})")  # nosemgrep

    # --- the only cross-product operations: finding queued work ----------------------------------
    op.execute(  # nosemgrep
        f"""
        CREATE FUNCTION {S}.claim_sync_run(p_worker text) RETURNS SETOF {S}.kb_sync_run
        LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, {S} AS $$
            UPDATE {S}.kb_sync_run r
               SET status = 'running', worker_id = p_worker, started_at = now(), heartbeat_at = now()
             WHERE r.run_id = (
                 SELECT run_id FROM {S}.kb_sync_run
                  WHERE status = 'queued' ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED)
            RETURNING r.*;
        $$
        """
    )
    op.execute(  # nosemgrep
        f"""
        CREATE FUNCTION {S}.requeue_stale_sync_runs(p_older interval, p_max int) RETURNS int
        LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, {S} AS $$
            WITH stale AS (
                UPDATE {S}.kb_sync_run
                   SET attempts = attempts + 1,
                       status = CASE WHEN attempts + 1 >= p_max THEN 'failed' ELSE 'queued' END,
                       worker_id = NULL,
                       error = CASE WHEN attempts + 1 >= p_max THEN 'worker lost' ELSE error END,
                       finished_at = CASE WHEN attempts + 1 >= p_max THEN now() ELSE NULL END
                 WHERE status = 'running'
                   AND coalesce(heartbeat_at, started_at, created_at) < now() - p_older
                RETURNING 1)
            SELECT count(*)::int FROM stale;
        $$
        """
    )
    op.execute(f"REVOKE ALL ON FUNCTION {S}.claim_sync_run(text) FROM PUBLIC")  # nosemgrep
    op.execute(f"REVOKE ALL ON FUNCTION {S}.requeue_stale_sync_runs(interval, int) FROM PUBLIC")  # nosemgrep

    # --- least privilege: the service connects as aegis_kb (created by docker/kb/postgres/init) -----
    op.execute(  # nosemgrep
        f"""
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'aegis_kb') THEN
            GRANT USAGE ON SCHEMA {S} TO aegis_kb;
            GRANT SELECT, INSERT, UPDATE, DELETE ON
              {S}.kb_source, {S}.kb_document, {S}.kb_sync_run, {S}.kb_embedding_cache, {S}.kb_idempotency
              TO aegis_kb;
            GRANT EXECUTE ON FUNCTION {S}.claim_sync_run(text) TO aegis_kb;
            GRANT EXECUTE ON FUNCTION {S}.requeue_stale_sync_runs(interval, int) TO aegis_kb;
          END IF;
        END $$
        """
    )


def downgrade() -> None:
    op.execute(f"DROP FUNCTION IF EXISTS {S}.requeue_stale_sync_runs(interval, int)")  # nosemgrep
    op.execute(f"DROP FUNCTION IF EXISTS {S}.claim_sync_run(text)")  # nosemgrep
    for table in ("kb_idempotency", "kb_embedding_cache", "kb_sync_run", "kb_document", "kb_source"):
        op.drop_table(table, schema=S)
