"""Workspaces, revisions and the repository source.

Revision ID: 0003_workspaces
Revises: 0002
Create Date: 2026-11-02
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0003_workspaces"
down_revision = "0002"
branch_labels = None
depends_on = None

_TS = sa.TIMESTAMP(timezone=True)
_UUID_PK = sa.text("gen_random_uuid()")


def upgrade() -> None:
    op.add_column("repositories", sa.Column("source", sa.Text))
    op.create_table(
        "workspaces",
        sa.Column("work_item_id", pg.UUID(as_uuid=True), sa.ForeignKey("work_items.id"), primary_key=True),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.Column("base_commit", sa.Text),
        sa.Column("released_at", _TS),
    )
    op.create_table(
        "revisions",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True, server_default=_UUID_PK),
        sa.Column("work_item_id", pg.UUID(as_uuid=True), sa.ForeignKey("work_items.id"), nullable=False),
        sa.Column("round", sa.Integer, nullable=False),
        sa.Column("number", sa.Integer, nullable=False),
        sa.Column("summary", sa.Text, nullable=False),
        sa.Column("files", pg.JSONB, nullable=False),
        sa.Column("diff", sa.Text, nullable=False),
        sa.Column("findings", pg.JSONB, nullable=False),
        sa.Column("accepted", sa.Boolean, nullable=False),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.UniqueConstraint("work_item_id", "number", name="uq_revisions_work_item_number"),
    )


def downgrade() -> None:
    op.drop_table("revisions")
    op.drop_table("workspaces")
    op.drop_column("repositories", "source")
