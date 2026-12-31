"""0020_plan_proposals

Phase 3, story 21 (decision G22): a proposal is a plan, approved once, run step by step.

- `action_decisions.plan`: the proposal's steps, filled from the incident, with the gate's
  answer for each;
- `approvals.plan`: every step's exact call and precondition, under one approval;
- `action_runs.step`: which step of the plan a run is.

Revision ID: 0020_plan_proposals
Revises: 0019_action_plans
Create Date: 2026-10-15 16:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0020_plan_proposals"
down_revision: str | None = "0019_action_plans"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "action_decisions",
        sa.Column("plan", postgresql.JSONB(none_as_null=True), nullable=True),
    )
    op.add_column(
        "approvals", sa.Column("plan", postgresql.JSONB(none_as_null=True), nullable=True)
    )
    op.add_column(
        "action_runs", sa.Column("step", sa.Integer(), nullable=False, server_default="0")
    )


def downgrade() -> None:
    op.drop_column("action_runs", "step")
    op.drop_column("approvals", "plan")
    op.drop_column("action_decisions", "plan")
