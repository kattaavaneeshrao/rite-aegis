"""0019_action_plans

Phase 3, story 19 (decisions G22, G23): action plans and previews.

- `rules.action_plan`: a fault's ordered fix, [{code, parameters}], approved as one (e.g. F04:
  remove the leftover data model, then an initial load);
- `actions.preview`: the call in words, shown on the approval.

Both are filled by the pack sync on the next backend start.

Revision ID: 0019_action_plans
Revises: 0018_dismissal_reviews
Create Date: 2026-10-16 09:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0019_action_plans"
down_revision: str | None = "0018_dismissal_reviews"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "rules", sa.Column("action_plan", postgresql.JSONB(none_as_null=True), nullable=True)
    )
    op.add_column(
        "actions", sa.Column("preview", sa.Text(), nullable=False, server_default="")
    )


def downgrade() -> None:
    op.drop_column("actions", "preview")
    op.drop_column("rules", "action_plan")
