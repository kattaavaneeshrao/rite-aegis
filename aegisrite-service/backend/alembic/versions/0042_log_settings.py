"""0042_log_settings

Story A-04: each application's log mapping (where a line's level, component, entity and request id
come from, decision G4) and its freshness schedule (the tables it loads on a schedule), kept in the
database and set by an Admin in the Catalog, or by a pack import. They were files in the pack.

Each row has a revision, so the signals service rebuilds its pipeline when one changes.

Revision ID: 0042_log_settings
Revises: 0041_people
Create Date: 2026-10-19 13:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0042_log_settings"
down_revision: str | None = "0041_people"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _table(name: str) -> None:
    op.create_table(
        name,
        sa.Column(
            "product_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("products.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("body", postgresql.JSONB(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("updated_by", sa.String(length=254), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )


def upgrade() -> None:
    _table("log_mappings")
    _table("freshness_schedules")


def downgrade() -> None:
    op.drop_table("freshness_schedules")
    op.drop_table("log_mappings")
