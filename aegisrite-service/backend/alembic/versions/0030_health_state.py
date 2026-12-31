"""0030_health_state

Console APIs, story C-04 (plan C4, C5): what the signals service knew only in memory, kept for
the console's System Health page.

- `table_freshness`: when each scheduled table's last load finished;
- `signal_sources`: each log source's (Loki connector's) state, written every status tick.

Revision ID: 0030_health_state
Revises: 0029_log_template_counts
Create Date: 2026-10-17 22:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0030_health_state"
down_revision: str | None = "0029_log_template_counts"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "table_freshness",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("product", sa.String(length=32), nullable=False),
        sa.Column("environment", sa.String(length=32), nullable=False),
        sa.Column("entity", sa.String(length=128), nullable=False),
        sa.Column("last_load_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index(
        "uq_table_freshness_key",
        "table_freshness",
        ["product", "environment", "entity"],
        unique=True,
    )
    op.create_table(
        "signal_sources",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("product", sa.String(length=32), nullable=False),
        sa.Column("environment", sa.String(length=32), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("events_published", sa.Integer(), nullable=False),
        sa.Column("consecutive_failures", sa.Integer(), nullable=False),
        sa.Column("last_success_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.String(length=500), nullable=True),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "uq_signal_sources_key", "signal_sources", ["product", "environment"], unique=True
    )


def downgrade() -> None:
    op.drop_index("uq_signal_sources_key", table_name="signal_sources")
    op.drop_table("signal_sources")
    op.drop_index("uq_table_freshness_key", table_name="table_freshness")
    op.drop_table("table_freshness")
