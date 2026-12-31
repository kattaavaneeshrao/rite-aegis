"""0069_ai_feedback

Thumbs up or down (with an optional reason) on a diagnosis, a fix or a code review, per agent, for
the Accuracy view.

Revision ID: 0069_ai_feedback
Revises: 0068_kb_backfill_marker
Create Date: 2026-11-12 14:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0069_ai_feedback"
down_revision: str | None = "0068_kb_backfill_marker"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "ai_feedback",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "incident_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("incidents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("subject", sa.String(length=16), nullable=False),
        sa.Column("agent_key", sa.String(length=32), nullable=False),
        sa.Column("ref", sa.String(length=64), nullable=True),
        sa.Column("verdict", sa.String(length=4), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("given_by", sa.String(length=128), nullable=False),
        sa.Column(
            "given_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "subject IN ('diagnosis', 'fix', 'code_review')", name="ck_ai_feedback_subject"
        ),
        sa.CheckConstraint("verdict IN ('up', 'down')", name="ck_ai_feedback_verdict"),
    )
    op.create_index("ix_ai_feedback_incident_id", "ai_feedback", ["incident_id"])
    op.create_index("ix_ai_feedback_given_at", "ai_feedback", ["given_at"])


def downgrade() -> None:
    op.drop_table("ai_feedback")
