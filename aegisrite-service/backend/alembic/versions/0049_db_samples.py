"""0049_db_samples

Database monitoring: one row per probe of a database box on a System Map, kept for 7 days. It holds
the sign-in and `SELECT 1` times and the sessions in use against the limit, from which a database's
usual response, the `db_slow` and `db_pool` incidents and the System Health page's database cards
are worked out. The signals service prunes rows older than 7 days as it writes.

Revision ID: 0049_db_samples
Revises: 0048_retention
Create Date: 2026-10-23 09:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0049_db_samples"
down_revision: str | None = "0048_retention"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "db_samples",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("product", sa.String(length=32), nullable=False),
        sa.Column("environment", sa.String(length=32), nullable=False),
        sa.Column("component_id", sa.String(length=40), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ok", sa.Boolean(), nullable=False),
        sa.Column("connect_ms", sa.Integer(), nullable=True),
        sa.Column("query_ms", sa.Integer(), nullable=True),
        sa.Column("sessions_used", sa.Integer(), nullable=True),
        sa.Column("sessions_max", sa.Integer(), nullable=True),
        sa.Column("detail", sa.Text(), nullable=True),
    )
    op.create_index(
        "ix_db_samples_component_at",
        "db_samples",
        ["product", "environment", "component_id", "at"],
    )


def downgrade() -> None:
    op.drop_index("ix_db_samples_component_at", table_name="db_samples")
    op.drop_table("db_samples")
