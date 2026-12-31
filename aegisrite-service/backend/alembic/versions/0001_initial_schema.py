"""0001_initial_schema

Revision ID: 0001_initial_schema
Revises: 
Create Date: 2026-10-11 14:50:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0001_initial_schema"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 1. audit_blocks table
    op.create_table(
        "audit_blocks",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("sequence_number", sa.BigInteger(), nullable=False),
        sa.Column("timestamp", sa.DateTime(timezone=True), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("prev_hash", sa.String(length=64), nullable=False),
        sa.Column("block_hash", sa.String(length=64), nullable=False),
    )
    op.create_index(
        "ix_audit_blocks_sequence_number",
        "audit_blocks",
        ["sequence_number"],
        unique=True,
    )
    op.create_index(
        "ix_audit_blocks_block_hash",
        "audit_blocks",
        ["block_hash"],
        unique=True,
    )
    op.create_index(
        "ix_audit_blocks_event_type",
        "audit_blocks",
        ["event_type"],
        unique=False,
    )
    op.create_index(
        "ix_audit_blocks_seq_hash",
        "audit_blocks",
        ["sequence_number", "block_hash"],
        unique=False,
    )

    # 2. incidents table
    op.create_table(
        "incidents",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("incident_key", sa.String(length=64), nullable=False),
        sa.Column("rule_id", sa.String(length=32), nullable=False),
        sa.Column("product", sa.String(length=64), nullable=False),
        sa.Column("environment", sa.String(length=32), nullable=False),
        sa.Column("severity", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("summary", sa.String(length=255), nullable=False),
        sa.Column("diagnostic_pack", postgresql.JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_incidents_incident_key",
        "incidents",
        ["incident_key"],
        unique=True,
    )
    op.create_index(
        "ix_incidents_rule_id",
        "incidents",
        ["rule_id"],
        unique=False,
    )
    op.create_index(
        "ix_incidents_product",
        "incidents",
        ["product"],
        unique=False,
    )
    op.create_index(
        "ix_incidents_status",
        "incidents",
        ["status"],
        unique=False,
    )
    op.create_index(
        "ix_incidents_rule_status",
        "incidents",
        ["rule_id", "status"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_incidents_rule_status", table_name="incidents")
    op.drop_index("ix_incidents_status", table_name="incidents")
    op.drop_index("ix_incidents_product", table_name="incidents")
    op.drop_index("ix_incidents_rule_id", table_name="incidents")
    op.drop_index("ix_incidents_incident_key", table_name="incidents")
    op.drop_table("incidents")

    op.drop_index("ix_audit_blocks_seq_hash", table_name="audit_blocks")
    op.drop_index("ix_audit_blocks_event_type", table_name="audit_blocks")
    op.drop_index("ix_audit_blocks_block_hash", table_name="audit_blocks")
    op.drop_index("ix_audit_blocks_sequence_number", table_name="audit_blocks")
    op.drop_table("audit_blocks")
