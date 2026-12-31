"""Test runs, the build plan of a work item and a repository's build override.

Revision ID: 0004_test_runs
Revises: 0003_workspaces
Create Date: 2026-11-03
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0004_test_runs"
down_revision = "0003_workspaces"
branch_labels = None
depends_on = None

_TS = sa.TIMESTAMP(timezone=True)
_UUID_PK = sa.text("gen_random_uuid()")


def upgrade() -> None:
    op.add_column("work_items", sa.Column("build_plan", pg.JSONB))
    op.add_column("repositories", sa.Column("build_override", pg.JSONB))
    op.create_table(
        "test_runs",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True, server_default=_UUID_PK),
        sa.Column("work_item_id", pg.UUID(as_uuid=True), sa.ForeignKey("work_items.id"), nullable=False),
        sa.Column("stage_run_id", pg.UUID(as_uuid=True), sa.ForeignKey("stage_runs.id")),
        sa.Column("side", sa.Text, nullable=False),
        sa.Column("base_commit", sa.Text, nullable=False),
        sa.Column("revision_number", sa.Integer),
        sa.Column("plan", pg.JSONB, nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("install_exit_code", sa.Integer),
        sa.Column("exit_code", sa.Integer),
        sa.Column("timed_out", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("summary", pg.JSONB, nullable=False),
        sa.Column("results", pg.JSONB),
        sa.Column("output_tail", sa.Text, nullable=False, server_default=""),
        sa.Column("started_at", _TS, nullable=False),
        sa.Column("finished_at", _TS, nullable=False),
        sa.CheckConstraint("side IN ('base', 'work')", name="ck_test_runs_side"),
        sa.CheckConstraint("status IN ('finished', 'error')", name="ck_test_runs_status"),
    )
    op.create_index("ix_test_runs_work_item_side", "test_runs", ["work_item_id", "side", "base_commit"])


def downgrade() -> None:
    op.drop_index("ix_test_runs_work_item_side", table_name="test_runs")
    op.drop_table("test_runs")
    op.drop_column("repositories", "build_override")
    op.drop_column("work_items", "build_plan")
