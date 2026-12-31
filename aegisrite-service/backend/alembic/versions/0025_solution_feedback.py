"""0025_solution_feedback

Phase 3, story 26 (decision G32): feedback on a suggested solution.

- `solution_feedback`: a person's Accept, Edit or Reject on one solution version, with an
  optional note; an edit keeps the person's text beside the draft; `expected_plan` says what
  it should have recommended, when they say. Exported to the solution evaluation set, like
  dismissal reviews.

Revision ID: 0025_solution_feedback
Revises: 0024_owners_and_requested_plans
Create Date: 2026-10-15 23:30:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0025_solution_feedback"
down_revision: str | None = "0024_owners_and_requested_plans"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "solution_feedback",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "solution_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("incident_solutions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "incident_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("incidents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("verdict", sa.String(8), nullable=False),
        sa.Column("edited_text", sa.Text(), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("expected_plan", postgresql.JSONB(none_as_null=True), nullable=True),
        sa.Column("given_by", sa.String(128), nullable=False),
        sa.Column(
            "given_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "verdict IN ('accept', 'edit', 'reject')", name="ck_solution_feedback_verdict"
        ),
        sa.CheckConstraint(
            "verdict <> 'edit' OR coalesce(length(trim(edited_text)), 0) > 0",
            name="ck_solution_feedback_edit_text",
        ),
    )
    op.create_index("ix_solution_feedback_incident_id", "solution_feedback", ["incident_id"])


def downgrade() -> None:
    op.drop_index("ix_solution_feedback_incident_id", table_name="solution_feedback")
    op.drop_table("solution_feedback")
