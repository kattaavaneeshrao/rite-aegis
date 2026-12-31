"""0008_fix_history

Resolution records (Phase 1, story 06; BR-COD-12, decision D5). Every closed incident gets one.
When nothing ran, the record is flagged `needs_review` until an Admin or Operator categorises
it. Only verified records and records categorised as fixed by hand are eligible to become fix
knowledge (`knowledge_eligible`, a generated column).

P0 incidents closed by 0006 get their record here, flagged like any other.

Revision ID: 0008_fix_history
Revises: 0007_agents_and_decisions
Create Date: 2026-10-12 12:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0008_fix_history"
down_revision: str | None = "0007_agents_and_decisions"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "fix_history",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            nullable=False,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "incident_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "incidents.id", name="fk_fix_history_incident_id_incidents", ondelete="RESTRICT"
            ),
            nullable=False,
        ),
        sa.Column("product", sa.String(length=64), nullable=False),
        sa.Column("environment", sa.String(length=32), nullable=False),
        sa.Column("rule_code", sa.String(length=32), nullable=False),
        sa.Column("entity", sa.String(length=128), nullable=False),
        sa.Column("component", sa.String(length=64), nullable=True),
        sa.Column("log_template", sa.Text(), nullable=True),
        sa.Column("root_cause", sa.Text(), nullable=True),
        sa.Column("resolution_type", sa.String(length=16), nullable=False),
        sa.Column("action_code", sa.String(length=16), nullable=True),
        sa.Column("outcome", sa.String(length=32), nullable=False),
        sa.Column("verified", sa.Boolean(), nullable=False),
        sa.Column("shadow", sa.Boolean(), nullable=False),
        sa.Column("close_reason", sa.String(length=32), nullable=False),
        sa.Column("review_status", sa.String(length=16), nullable=False),
        sa.Column("category", sa.String(length=32), nullable=True),
        sa.Column("category_note", sa.Text(), nullable=True),
        sa.Column("categorised_by", sa.String(length=128), nullable=True),
        sa.Column("categorised_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "knowledge_eligible",
            sa.Boolean(),
            sa.Computed("verified OR coalesce(category = 'fixed_manually', false)", persisted=True),
        ),
        sa.Column("ticket", sa.String(length=64), nullable=True),
        sa.Column("mr_url", sa.String(length=512), nullable=True),
        sa.Column("files_changed", postgresql.ARRAY(sa.Text()), nullable=True),
        sa.Column("reviewer", sa.String(length=128), nullable=True),
        sa.Column("opened_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("time_to_close_seconds", sa.Integer(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("incident_id", name="uq_fix_history_incident_id"),
        sa.CheckConstraint(
            "resolution_type IN ('none', 'action', 'code_fix', 'manual')",
            name="ck_fix_history_type",
        ),
        sa.CheckConstraint(
            "review_status IN ('needs_review', 'categorised', 'not_required')",
            name="ck_fix_history_review",
        ),
        sa.CheckConstraint(
            "category IS NULL OR category IN ('false_positive', 'self_cleared', 'fixed_manually', "
            "'duplicate', 'not_actionable')",
            name="ck_fix_history_category",
        ),
        sa.CheckConstraint(
            "category IS DISTINCT FROM 'fixed_manually' "
            "OR coalesce(length(trim(category_note)), 0) > 0",
            name="ck_fix_history_manual_note",
        ),
    )
    op.create_index("ix_fix_history_review_status", "fix_history", ["review_status"])

    op.execute(
        """
        INSERT INTO fix_history (
            incident_id, product, environment, rule_code, entity, resolution_type, outcome,
            verified, shadow, close_reason, review_status, opened_at, closed_at,
            time_to_close_seconds
        )
        SELECT id, product, environment, rule_id, entity, 'none', 'closed_no_action',
               false, false, close_reason, 'needs_review', first_seen_at, closed_at,
               greatest(0, extract(epoch FROM closed_at - first_seen_at))::integer
        FROM incidents
        WHERE close_reason = 'migrated'
        """
    )
    op.execute(
        """
        INSERT INTO incident_events
            (id, incident_id, seq, type, occurred_at, actor, actor_type, data)
        SELECT gen_random_uuid(), f.incident_id,
               (SELECT max(seq) + 1 FROM incident_events e WHERE e.incident_id = f.incident_id),
               'RESOLUTION_RECORDED', f.closed_at, 'system:migration', 'system',
               jsonb_build_object('fix_history_id', f.id, 'review_status', f.review_status)
        FROM fix_history f
        """
    )


def downgrade() -> None:
    op.execute("DELETE FROM incident_events WHERE type IN ('RESOLUTION_RECORDED', "
               "'RESOLUTION_CATEGORISED')")
    op.drop_index("ix_fix_history_review_status", table_name="fix_history")
    op.drop_table("fix_history")
