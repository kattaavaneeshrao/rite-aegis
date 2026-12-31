"""0072_registry_soft_delete

An application or environment that has incidents is deleted softly: the row stays, marked with
when, by whom and why, so its incidents and their history stay in the database as history; every
query hides it (app/models/soft_delete.py). One with no incidents is deleted for real instead.

Downgrade drops the three columns from both tables (a soft-deleted row then shows again).

Revision ID: 0072_registry_soft_delete
Revises: 0071_act_links
Create Date: 2026-11-17 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0072_registry_soft_delete"
down_revision: str | None = "0071_act_links"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("products", "environments")


def upgrade() -> None:
    for table in _TABLES:
        op.add_column(table, sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))
        op.add_column(table, sa.Column("deleted_by", sa.String(255), nullable=True))
        op.add_column(table, sa.Column("delete_reason", sa.Text(), nullable=True))


def downgrade() -> None:
    for table in _TABLES:
        op.drop_column(table, "delete_reason")
        op.drop_column(table, "deleted_by")
        op.drop_column(table, "deleted_at")
