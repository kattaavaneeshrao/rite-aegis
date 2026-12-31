"""Webhooks of GitLab, Bitbucket Cloud and Azure DevOps: the delivery table remembers which host sent a delivery.

`github_deliveries` keeps its name and primary key; the ids of the new hosts are stored as `<provider>:<id>`, so they cannot
collide with GitHub's. Existing rows are GitHub's (the column default).

Revision ID: 0011_host_webhooks
Revises: 0010_more_git_providers
Create Date: 2026-11-12
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0011_host_webhooks"
down_revision = "0010_more_git_providers"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "github_deliveries",
        sa.Column("provider", sa.Text, nullable=False, server_default="github"),
    )


def downgrade() -> None:
    op.execute("DELETE FROM github_deliveries WHERE provider <> 'github'")
    op.drop_column("github_deliveries", "provider")
