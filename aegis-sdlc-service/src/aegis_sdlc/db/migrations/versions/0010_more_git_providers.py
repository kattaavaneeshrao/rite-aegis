"""Code hosts: Bitbucket Cloud and Azure DevOps join GitHub and GitLab; a work item remembers the host its request named.

The provider check constraint of 0009 is replaced by one that also allows `bitbucket` and `azure`. `work_items.repo_host`
holds the `host` of the request (null for items received before this revision, which intake does not check).

Revision ID: 0010_more_git_providers
Revises: 0009_git_providers
Create Date: 2026-11-12
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0010_more_git_providers"
down_revision = "0009_git_providers"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint("ck_repositories_provider", "repositories", type_="check")
    op.create_check_constraint(
        "ck_repositories_provider",
        "repositories",
        "provider IN ('github', 'gitlab', 'bitbucket', 'azure')",
    )
    op.add_column("work_items", sa.Column("repo_host", sa.Text))


def downgrade() -> None:
    op.drop_column("work_items", "repo_host")
    op.drop_constraint("ck_repositories_provider", "repositories", type_="check")
    op.create_check_constraint("ck_repositories_provider", "repositories", "provider IN ('github', 'gitlab')")
