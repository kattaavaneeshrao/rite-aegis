"""Screenshots: a repository's preview profile and the pages the tester screenshots from base and from the change.

Revision ID: 0013_screenshots
Revises: 0012_revert_opened
Create Date: 2026-11-16
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0013_screenshots"
down_revision: str | None = "0012_revert_opened"
branch_labels = None
depends_on = None

_TS = sa.TIMESTAMP(timezone=True)
_UUID_PK = sa.text("gen_random_uuid()")


def upgrade() -> None:
    op.add_column("repositories", sa.Column("preview", pg.JSONB))
    op.create_table(
        "screenshots",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True, server_default=_UUID_PK),
        sa.Column("work_item_id", pg.UUID(as_uuid=True), sa.ForeignKey("work_items.id"), nullable=False),
        sa.Column("stage_run_id", pg.UUID(as_uuid=True), sa.ForeignKey("stage_runs.id")),
        sa.Column("side", sa.Text, nullable=False),
        sa.Column("ordinal", sa.Integer, nullable=False),
        sa.Column("page_path", sa.Text, nullable=False),
        sa.Column("page_status", sa.Integer),
        sa.Column("title", sa.Text),
        sa.Column("error", sa.Text),
        sa.Column("png", sa.LargeBinary),
        sa.Column("sha256", sa.Text),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.CheckConstraint("side IN ('base', 'work')", name="ck_screenshots_side"),
    )
    op.create_index("ix_screenshots_work_item", "screenshots", ["work_item_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_screenshots_work_item", table_name="screenshots")
    op.drop_table("screenshots")
    op.drop_column("repositories", "preview")
