"""Code hosts: which provider (GitHub or GitLab) a repository lives on, and the host of a GitLab repository.

Existing repositories are GitHub ones (the column default). `host_url` is only read for GitLab; unset means
`https://gitlab.com`. No token is stored anywhere: GitLab access tokens come from the environment.

Revision ID: 0009_git_providers
Revises: 0008_v5_stages_events
Create Date: 2026-11-12
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0009_git_providers"
down_revision = "0008_v5_stages_events"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("repositories", sa.Column("provider", sa.Text, nullable=False, server_default="github"))
    op.add_column("repositories", sa.Column("host_url", sa.Text))
    op.create_check_constraint("ck_repositories_provider", "repositories", "provider IN ('github', 'gitlab')")


def downgrade() -> None:
    op.drop_constraint("ck_repositories_provider", "repositories", type_="check")
    op.drop_column("repositories", "host_url")
    op.drop_column("repositories", "provider")
