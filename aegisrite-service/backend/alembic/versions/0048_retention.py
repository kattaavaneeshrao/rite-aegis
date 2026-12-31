"""0048_retention

How long Aegis keeps Ask Aegis conversations and the audit ledger (the user's call, 21 Oct): one
setting each, chosen by an Admin from 1 week, 1 month, 3 months, 6 months or 1 year, 6 months to
start. A daily Celery task removes what has aged out, day by day.

The ledger stays append-only for every change but that one: its trigger now lets a DELETE through
only inside a transaction that set `aegis.audit_prune` to 'on', which the retention task alone
does. UPDATE and TRUNCATE are refused as before. Each removal leaves a checkpoint, the last removed
block's sequence and hash, so the remaining chain is still verified from where it starts.

Revision ID: 0048_retention
Revises: 0047_detection_mode
Create Date: 2026-10-21 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0048_retention"
down_revision: str | None = "0047_detection_mode"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ORIGINAL_FUNCTION = """
CREATE OR REPLACE FUNCTION audit_blocks_reject_change() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'audit_blocks is append-only: % is not allowed', TG_OP
        USING ERRCODE = 'insufficient_privilege';
END
$$
"""

RETENTION_FUNCTION = """
CREATE OR REPLACE FUNCTION audit_blocks_reject_change() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    -- The retention task removes blocks past the Admin's period, and only it sets this.
    IF TG_OP = 'DELETE' AND current_setting('aegis.audit_prune', true) = 'on' THEN
        RETURN OLD;
    END IF;
    RAISE EXCEPTION 'audit_blocks is append-only: % is not allowed', TG_OP
        USING ERRCODE = 'insufficient_privilege';
END
$$
"""


def upgrade() -> None:
    op.create_table(
        "retention_settings",
        sa.Column("kind", sa.String(length=32), primary_key=True),
        sa.Column("days", sa.Integer(), nullable=False),
        sa.Column("updated_by", sa.String(length=254), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "last_removed",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.CheckConstraint(
            "kind IN ('ask_conversations', 'audit_ledger')", name="ck_retention_settings_kind"
        ),
        sa.CheckConstraint("days IN (7, 30, 90, 180, 365)", name="ck_retention_settings_days"),
    )
    op.execute(
        "INSERT INTO retention_settings (kind, days, updated_by, updated_at) VALUES "
        "('ask_conversations', 180, 'system:aegis', now()), "
        "('audit_ledger', 180, 'system:aegis', now())"
    )
    op.create_table(
        "audit_checkpoints",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("sequence_number", sa.BigInteger(), nullable=False),
        sa.Column("block_hash", sa.String(length=64), nullable=False),
        sa.Column("blocks_removed", sa.Integer(), nullable=False),
        sa.Column("removed_before", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_ask_messages_created_at", "ask_messages", ["created_at"])
    op.execute(RETENTION_FUNCTION)


def downgrade() -> None:
    op.execute(ORIGINAL_FUNCTION)
    op.drop_index("ix_ask_messages_created_at", table_name="ask_messages")
    op.drop_table("audit_checkpoints")
    op.drop_table("retention_settings")
