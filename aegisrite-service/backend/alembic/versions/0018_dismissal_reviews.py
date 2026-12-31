"""0018_dismissal_reviews

Phase 3, story 15 (detection plan 9): the weekly review of dismissals.

- `dismissal_reviews`: a dismissal sampled for the week's review (every one below the review's
  confidence, plus some at random), and the reviewer's verdict: correct, or should have been an
  incident.

Revision ID: 0018_dismissal_reviews
Revises: 0017_suspected_incidents
Create Date: 2026-10-15 18:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0018_dismissal_reviews"
down_revision: str | None = "0017_suspected_incidents"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "dismissal_reviews",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("decision_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("candidate_id", sa.String(length=26), nullable=False),
        sa.Column("product", sa.String(length=32), nullable=False),
        sa.Column("environment", sa.String(length=32), nullable=False),
        sa.Column("week", sa.Date(), nullable=False),
        sa.Column("sampled_reason", sa.String(length=16), nullable=False),
        sa.Column("verdict", sa.String(length=32), nullable=True),
        sa.Column("expected_rule", sa.String(length=16), nullable=True),
        sa.Column("reviewer", sa.String(length=128), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "sampled_reason IN ('low_confidence', 'random')",
            name="ck_dismissal_reviews_sampled_reason",
        ),
        sa.CheckConstraint(
            "verdict IS NULL OR verdict IN ('correct', 'should_have_been_incident')",
            name="ck_dismissal_reviews_verdict",
        ),
    )
    op.create_index(
        "uq_dismissal_reviews_decision", "dismissal_reviews", ["decision_id"], unique=True
    )
    op.create_index("ix_dismissal_reviews_week", "dismissal_reviews", ["product", "week"])


def downgrade() -> None:
    op.drop_index("ix_dismissal_reviews_week", table_name="dismissal_reviews")
    op.drop_index("uq_dismissal_reviews_decision", table_name="dismissal_reviews")
    op.drop_table("dismissal_reviews")
