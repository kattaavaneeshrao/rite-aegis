"""The GitHub adapter: the published head commit and CI state on a work item, and webhook delivery ids.

No token is stored anywhere: `repositories.installation_id` (already there) is the only installation metadata.

Revision ID: 0006_github_adapter
Revises: 0005_step_events
Create Date: 2026-11-04
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0006_github_adapter"
down_revision = "0005_step_events"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("work_items", sa.Column("head_sha", sa.Text))
    op.add_column("work_items", sa.Column("ci_state", sa.Text))
    op.add_column("work_items", sa.Column("git_polled_at", sa.TIMESTAMP(timezone=True)))
    op.create_table(
        "github_deliveries",
        sa.Column("delivery_id", sa.Text, primary_key=True),
        sa.Column("event", sa.Text, nullable=False),
        sa.Column("repository", sa.Text, nullable=False),
        sa.Column(
            "received_at", sa.TIMESTAMP(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
    )
    op.create_index("ix_github_deliveries_received_at", "github_deliveries", ["received_at"])


def downgrade() -> None:
    op.drop_index("ix_github_deliveries_received_at", table_name="github_deliveries")
    op.drop_table("github_deliveries")
    op.drop_column("work_items", "git_polled_at")
    op.drop_column("work_items", "ci_state")
    op.drop_column("work_items", "head_sha")
