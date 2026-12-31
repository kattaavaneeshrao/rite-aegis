"""0075_product_repositories

The code repository of each application, on GitHub, GitLab, Bitbucket Cloud or Azure DevOps, set by
an Admin in the console, and each environment's branch, app URLs and SDLC registration.
Where an application has no row, SDLC_REPOSITORIES applies as before.

Downgrade drops both tables (the env setting then applies again).

Revision ID: 0075_product_repositories
Revises: 0074_email_settings
Create Date: 2026-11-18 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0075_product_repositories"
down_revision: str | None = "0074_email_settings"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "product_repositories",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "product_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("products.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("provider", sa.String(16), nullable=False),
        sa.Column("owner", sa.String(200), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("host_url", sa.String(255), nullable=True),
        sa.Column("updated_by", sa.String(254), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "provider IN ('github', 'gitlab', 'bitbucket', 'azure')",
            name="ck_product_repositories_provider",
        ),
    )
    op.create_table(
        "environment_repositories",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "environment_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("environments.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("base_branch", sa.String(255), nullable=False),
        sa.Column("app_url", sa.String(500), nullable=True),
        sa.Column("version_url", sa.String(500), nullable=True),
        sa.Column("allow_writes", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("sdlc_registered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sdlc_message", sa.String(500), nullable=True),
        sa.Column("updated_by", sa.String(254), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("environment_repositories")
    op.drop_table("product_repositories")
