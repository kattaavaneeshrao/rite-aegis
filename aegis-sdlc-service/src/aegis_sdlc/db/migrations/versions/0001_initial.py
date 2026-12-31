"""Initial schema: clients, repositories, work items, event outbox, nonces, step log, control.

Revision ID: 0001
Revises:
Create Date: 2026-11-02
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

# The lists below are written out on purpose: a revision must not change meaning when the
# application's constants change. A test compares them with aegis_sdlc.core.domain.
_STATUSES = (
    "'RECEIVED', 'REJECTED', 'ACCEPTED', 'PLANNING', 'NEEDS_INFO', 'WRITING_TEST', 'CODING', 'TESTING', "
    "'SCANNING', 'REVIEWING', 'PR_OPEN', 'DONE', 'MERGED', 'CLOSED', 'FAILED', 'CANCELLED'"
)
_EVENT_TYPES = (
    "'accepted', 'rejected', 'needs_info', 'not_reproducible', 'pr_opened', 'done', 'rework', 'merged', "
    "'closed', 'failed'"
)
_STEP_KINDS = "'decision', 'check', 'model_call', 'tool_call', 'event'"

_NOW = sa.text("now()")
_UUID_PK = sa.text("gen_random_uuid()")


def upgrade() -> None:
    op.create_table(
        "clients",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("webhook_url", sa.Text, nullable=False),
        sa.Column("jwks_url", sa.Text, nullable=False),
        sa.Column("enabled", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("stopped", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("stop_reason", sa.Text),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=_NOW),
    )

    op.create_table(
        "repositories",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True, server_default=_UUID_PK),
        sa.Column("client_id", sa.Text, sa.ForeignKey("clients.id"), nullable=False),
        sa.Column("host", sa.Text, nullable=False),
        sa.Column("owner", sa.Text, nullable=False),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("default_base_branch", sa.Text, nullable=False),
        sa.Column("allowed", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("installation_id", sa.BigInteger),
        sa.Column("protected_paths", pg.JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=_NOW),
        sa.CheckConstraint("host IN ('github')", name="ck_repositories_host"),
        sa.UniqueConstraint("client_id", "host", "owner", "name", name="uq_repositories_client_repo"),
    )

    op.create_table(
        "work_items",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True, server_default=_UUID_PK),
        sa.Column("client_id", sa.Text, sa.ForeignKey("clients.id"), nullable=False),
        sa.Column("idempotency_key", sa.Text, nullable=False),
        sa.Column("request_hash", sa.Text, nullable=False),
        sa.Column("incident_id", sa.Text, nullable=False),
        sa.Column("diagnosis_id", sa.Text, nullable=False),
        sa.Column("plan_id", sa.Text, nullable=False),
        sa.Column("approval_id", sa.Text, nullable=False),
        sa.Column("approver", sa.Text, nullable=False),
        sa.Column("requester", sa.Text, nullable=False),
        sa.Column("repository_id", pg.UUID(as_uuid=True), sa.ForeignKey("repositories.id")),
        sa.Column("repo_full_name", sa.Text, nullable=False),
        sa.Column("base_branch", sa.Text, nullable=False),
        sa.Column("acceptance_check", sa.Text, nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("round", sa.Integer, nullable=False, server_default=sa.text("0")),
        sa.Column("reproducible", sa.Boolean),
        sa.Column("not_reproducible_reason", sa.Text),
        sa.Column("branch_name", sa.Text),
        sa.Column("pr_number", sa.Integer),
        sa.Column("pr_url", sa.Text),
        sa.Column("reason", sa.Text),
        sa.Column("reason_detail", sa.Text),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=_NOW),
        sa.Column("updated_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=_NOW),
        sa.Column("version", sa.Integer, nullable=False, server_default=sa.text("1")),
        sa.UniqueConstraint("client_id", "idempotency_key", name="uq_work_items_client_idempotency"),
        sa.CheckConstraint(f"status IN ({_STATUSES})", name="ck_work_items_status"),
        sa.CheckConstraint("round BETWEEN 0 AND 3", name="ck_work_items_round"),
    )
    op.create_index("ix_work_items_repository_status", "work_items", ["repository_id", "status"])
    op.create_index("ix_work_items_created_at", "work_items", ["created_at"])

    op.create_table(
        "work_item_events",
        sa.Column("event_id", sa.Text, primary_key=True),
        sa.Column("work_item_id", pg.UUID(as_uuid=True), sa.ForeignKey("work_items.id"), nullable=False),
        sa.Column("client_id", sa.Text, sa.ForeignKey("clients.id"), nullable=False),
        sa.Column("type", sa.Text, nullable=False),
        sa.Column("payload", pg.JSONB, nullable=False),
        sa.Column("occurred_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=_NOW),
        sa.Column("delivered_at", sa.TIMESTAMP(timezone=True)),
        sa.Column("attempts", sa.Integer, nullable=False, server_default=sa.text("0")),
        sa.Column("next_attempt_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=_NOW),
        sa.Column("last_error", sa.Text),
        sa.CheckConstraint(f"type IN ({_EVENT_TYPES})", name="ck_work_item_events_type"),
    )
    op.create_index(
        "ix_work_item_events_pending",
        "work_item_events",
        ["next_attempt_at"],
        postgresql_where=sa.text("delivered_at IS NULL"),
    )

    op.create_table(
        "request_nonces",
        sa.Column("jti", sa.Text, primary_key=True),
        sa.Column("client_id", sa.Text, nullable=False),
        sa.Column("expires_at", sa.TIMESTAMP(timezone=True), nullable=False),
    )
    op.create_index("ix_request_nonces_expires_at", "request_nonces", ["expires_at"])

    op.create_table(
        "step_log",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("work_item_id", pg.UUID(as_uuid=True), sa.ForeignKey("work_items.id")),
        sa.Column("stage", sa.Text, nullable=False),
        sa.Column("round", sa.Integer, nullable=False),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("input", pg.JSONB, nullable=False),
        sa.Column("rationale", sa.Text, nullable=False),
        sa.Column("decision", sa.Text, nullable=False),
        sa.Column("output", pg.JSONB, nullable=False),
        sa.Column("at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("prev_hash", sa.Text, nullable=False),
        sa.Column("hash", sa.Text, nullable=False),
        sa.CheckConstraint(f"kind IN ({_STEP_KINDS})", name="ck_step_log_kind"),
        sa.UniqueConstraint("hash", name="uq_step_log_hash"),
    )

    control = op.create_table(
        "control",
        sa.Column("key", sa.Text, primary_key=True),
        sa.Column("stopped", sa.Boolean, nullable=False),
        sa.Column("reason", sa.Text),
        sa.Column("changed_by", sa.Text),
        sa.Column("changed_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=_NOW),
    )
    op.bulk_insert(control, [{"key": "global", "stopped": False}])


def downgrade() -> None:
    op.drop_table("control")
    op.drop_table("step_log")
    op.drop_index("ix_request_nonces_expires_at", table_name="request_nonces")
    op.drop_table("request_nonces")
    op.drop_index("ix_work_item_events_pending", table_name="work_item_events")
    op.drop_table("work_item_events")
    op.drop_index("ix_work_items_created_at", table_name="work_items")
    op.drop_index("ix_work_items_repository_status", table_name="work_items")
    op.drop_table("work_items")
    op.drop_table("repositories")
    op.drop_table("clients")
