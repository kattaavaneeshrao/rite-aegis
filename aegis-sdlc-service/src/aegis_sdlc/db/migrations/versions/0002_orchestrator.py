"""Orchestrator: stage runs, questions, and the queueing columns on work items.

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-02
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

# Written out on purpose (see 0001); a test compares them with aegis_sdlc.core.domain.
_STATUSES = (
    "'RECEIVED', 'REJECTED', 'ACCEPTED', 'PLANNING', 'NEEDS_INFO', 'WRITING_TEST', 'CODING', 'TESTING', "
    "'SCANNING', 'REVIEWING', 'PR_OPEN', 'DONE', 'MERGED', 'CLOSED', 'FAILED', 'CANCELLED'"
)
_STAGES = "'planner', 'qa', 'coder', 'tester', 'scanner', 'reviewer', 'publisher'"
_RUN_STATUSES = "'dispatched', 'running', 'succeeded', 'failed', 'abandoned'"

_TS = sa.TIMESTAMP(timezone=True)
_UUID_PK = sa.text("gen_random_uuid()")


def upgrade() -> None:
    op.create_table(
        "stage_runs",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True, server_default=_UUID_PK),
        sa.Column("work_item_id", pg.UUID(as_uuid=True), sa.ForeignKey("work_items.id"), nullable=False),
        sa.Column("stage", sa.Text, nullable=False),
        sa.Column("round", sa.Integer, nullable=False),
        sa.Column("attempt", sa.Integer, nullable=False, server_default=sa.text("1")),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("dispatched_at", _TS, nullable=False),
        sa.Column("started_at", _TS),
        sa.Column("deadline_at", _TS),
        sa.Column("finished_at", _TS),
        sa.Column("result", pg.JSONB),
        sa.CheckConstraint(f"stage IN ({_STAGES})", name="ck_stage_runs_stage"),
        sa.CheckConstraint(f"status IN ({_RUN_STATUSES})", name="ck_stage_runs_status"),
    )
    op.create_index("ix_stage_runs_work_item_dispatched", "stage_runs", ["work_item_id", "dispatched_at"])
    op.create_index(
        "ix_stage_runs_deadline",
        "stage_runs",
        ["deadline_at"],
        postgresql_where=sa.text("status = 'running'"),
    )

    op.create_table(
        "questions",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True, server_default=_UUID_PK),
        sa.Column("work_item_id", pg.UUID(as_uuid=True), sa.ForeignKey("work_items.id"), nullable=False),
        sa.Column("stage", sa.Text, nullable=False),
        sa.Column("round", sa.Integer, nullable=False),
        sa.Column("question", sa.Text, nullable=False),
        sa.Column("resume_status", sa.Text, nullable=False),
        sa.Column("asked_at", _TS, nullable=False),
        sa.Column("answered_at", _TS),
        sa.Column("answer", sa.Text),
        sa.Column("answered_by", sa.Text),
        sa.Column("reminders_sent", sa.Integer, nullable=False, server_default=sa.text("0")),
        sa.Column("last_reminded_at", _TS),
    )
    op.create_index(
        "uq_questions_one_open",
        "questions",
        ["work_item_id"],
        unique=True,
        postgresql_where=sa.text("answered_at IS NULL"),
    )

    op.add_column("work_items", sa.Column("next_status", sa.Text))
    op.add_column("work_items", sa.Column("queued_at", _TS))
    op.add_column("work_items", sa.Column("current_stage_run_id", pg.UUID(as_uuid=True)))
    op.add_column("work_items", sa.Column("summary", pg.JSONB))
    op.add_column("work_items", sa.Column("findings", pg.JSONB))
    op.add_column(
        "work_items",
        sa.Column("intake_dispatched_at", _TS, nullable=False, server_default=sa.text("now()")),
    )
    op.create_foreign_key(
        "fk_work_items_current_stage_run", "work_items", "stage_runs", ["current_stage_run_id"], ["id"]
    )
    op.create_check_constraint(
        "ck_work_items_next_status", "work_items", f"next_status IS NULL OR next_status IN ({_STATUSES})"
    )
    op.create_index(
        "ix_work_items_queued",
        "work_items",
        ["queued_at"],
        postgresql_where=sa.text("next_status IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_work_items_queued", table_name="work_items")
    op.drop_constraint("ck_work_items_next_status", "work_items", type_="check")
    op.drop_constraint("fk_work_items_current_stage_run", "work_items", type_="foreignkey")
    for column in (
        "intake_dispatched_at",
        "findings",
        "summary",
        "current_stage_run_id",
        "queued_at",
        "next_status",
    ):
        op.drop_column("work_items", column)
    op.drop_index("uq_questions_one_open", table_name="questions")
    op.drop_table("questions")
    op.drop_index("ix_stage_runs_deadline", table_name="stage_runs")
    op.drop_index("ix_stage_runs_work_item_dispatched", table_name="stage_runs")
    op.drop_table("stage_runs")
