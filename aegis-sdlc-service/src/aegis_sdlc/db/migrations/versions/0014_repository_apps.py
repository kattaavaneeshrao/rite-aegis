"""One app profile per environment of a repository, and the environment a work item names.

The four `app_*` columns of `repositories` stay: they are the default profile, used when a work item names no
environment or one without a profile of its own.

Revision ID: 0014_repository_apps
Revises: 0013_screenshots
Create Date: 2026-11-18
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0014_repository_apps"
down_revision: str | None = "0013_screenshots"
branch_labels = None
depends_on = None

_TS = sa.TIMESTAMP(timezone=True)
_UUID_PK = sa.text("gen_random_uuid()")


def upgrade() -> None:
    op.create_table(
        "repository_apps",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True, server_default=_UUID_PK),
        sa.Column("repository_id", pg.UUID(as_uuid=True), sa.ForeignKey("repositories.id"), nullable=False),
        sa.Column("environment", sa.Text, nullable=False),
        sa.Column("app_url", sa.Text, nullable=False),
        sa.Column("app_version_url", sa.Text),
        sa.Column("app_write_allowed", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("app_auth_env", sa.Text),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.UniqueConstraint("repository_id", "environment", name="uq_repository_apps_environment"),
    )
    op.add_column("work_items", sa.Column("environment", sa.Text))


def downgrade() -> None:
    op.drop_column("work_items", "environment")
    op.drop_table("repository_apps")
