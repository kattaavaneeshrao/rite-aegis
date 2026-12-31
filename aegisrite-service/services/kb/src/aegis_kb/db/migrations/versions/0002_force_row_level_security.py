"""row-level security binds the table owner too

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-10

0001 *enabled* row-level security: it binds every role except the tables' owner. That is enough when the service
connects as its own non-owner role (aegis_kb) and only migrations run as the owner. Where only one login is available
(the owner runs the service too, e.g. a schema per environment in a shared database), the product scope would then not
apply at all. FORCE makes it bind the owner as well.

The two SECURITY DEFINER queue functions run as the owner and must still see every product's runs. They now set
``aegis.all_products`` for the length of the call, and a policy on kb_sync_run, for the owner only, lets that setting
through. Any other role (aegis_kb) gains nothing from setting it: the policy does not apply to it. The owner could set it
in a session of its own, but the owner can also switch row-level security off; FORCE is a guard against a query that
forgets the product scope, not against the owner.

The functions set it in their body (PL/pgSQL, set_config, then put back), not with a function-level ``SET`` clause:
since PostgreSQL 15 a role that is not a superuser may not attach a custom setting to a function ("permission denied to
set parameter"), and on a shared server the owner is an ordinary login.
"""

from __future__ import annotations

from alembic import op

from aegis_kb.db.tables import SCHEMA

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

S = SCHEMA
# `# nosemgrep` below: the f-strings put in only identifiers (S, which check_schema() limits to
# [a-z_][a-z0-9_]{0,62} and never pg_*, and table names from this file) and fixed SQL. PostgreSQL
# can't take an identifier as a bound parameter, so the SQL is composed here; no input reaches it.
TABLES = ("kb_source", "kb_document", "kb_sync_run")


def _queue_functions_0001() -> None:
    """0001's functions, as downgrade puts them back."""
    op.execute(  # nosemgrep
        f"""
        CREATE OR REPLACE FUNCTION {S}.claim_sync_run(p_worker text) RETURNS SETOF {S}.kb_sync_run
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
        CREATE OR REPLACE FUNCTION {S}.requeue_stale_sync_runs(p_older interval, p_max int) RETURNS int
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


def _queue_functions_all_products() -> None:
    """The same work, with aegis.all_products 'on' while it runs and put back after (an error aborts the caller's
    transaction or subtransaction, which puts it back too)."""
    op.execute(  # nosemgrep
        f"""
        CREATE OR REPLACE FUNCTION {S}.claim_sync_run(p_worker text) RETURNS SETOF {S}.kb_sync_run
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, {S} AS $$
        DECLARE
            prev text := current_setting('aegis.all_products', true);
        BEGIN
            PERFORM set_config('aegis.all_products', 'on', true);
            RETURN QUERY
                WITH claimed AS (
                    UPDATE {S}.kb_sync_run r
                       SET status = 'running', worker_id = p_worker, started_at = now(), heartbeat_at = now()
                     WHERE r.run_id = (
                         SELECT q.run_id FROM {S}.kb_sync_run q
                          WHERE q.status = 'queued' ORDER BY q.created_at LIMIT 1 FOR UPDATE SKIP LOCKED)
                    RETURNING r.*)
                SELECT * FROM claimed;
            PERFORM set_config('aegis.all_products', coalesce(prev, ''), true);
        END
        $$
        """
    )
    op.execute(  # nosemgrep
        f"""
        CREATE OR REPLACE FUNCTION {S}.requeue_stale_sync_runs(p_older interval, p_max int) RETURNS int
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, {S} AS $$
        DECLARE
            prev text := current_setting('aegis.all_products', true);
            requeued int;
        BEGIN
            PERFORM set_config('aegis.all_products', 'on', true);
            WITH stale AS (
                UPDATE {S}.kb_sync_run r
                   SET attempts = r.attempts + 1,
                       status = CASE WHEN r.attempts + 1 >= p_max THEN 'failed' ELSE 'queued' END,
                       worker_id = NULL,
                       error = CASE WHEN r.attempts + 1 >= p_max THEN 'worker lost' ELSE r.error END,
                       finished_at = CASE WHEN r.attempts + 1 >= p_max THEN now() ELSE NULL END
                 WHERE r.status = 'running'
                   AND coalesce(r.heartbeat_at, r.started_at, r.created_at) < now() - p_older
                RETURNING 1)
            SELECT count(*)::int INTO requeued FROM stale;
            PERFORM set_config('aegis.all_products', coalesce(prev, ''), true);
            RETURN requeued;
        END
        $$
        """
    )


def upgrade() -> None:
    for table in TABLES:
        op.execute(f"ALTER TABLE {S}.{table} FORCE ROW LEVEL SECURITY")  # nosemgrep
    # TO CURRENT_USER: the role running the migrations, which owns the tables and the functions.
    op.execute(
        f"CREATE POLICY run_queue ON {S}.kb_sync_run TO CURRENT_USER "
        "USING (current_setting('aegis.all_products', true) = 'on')"
    )
    _queue_functions_all_products()


def downgrade() -> None:
    _queue_functions_0001()
    op.execute(f"DROP POLICY IF EXISTS run_queue ON {S}.kb_sync_run")  # nosemgrep
    for table in TABLES:
        op.execute(f"ALTER TABLE {S}.{table} NO FORCE ROW LEVEL SECURITY")  # nosemgrep
