"""0076_signal_lines_time_range

The console's log stream reads a time range (Last 5 minutes ... Last 4 days) of one
environment's lines. With SIGNAL_LINES_RETENTION_HOURS raised to 4 days the table holds four
times as many rows, so the range is read through an index on (product, environment, time)
instead of scanning every environment's lines in that time.

Revision ID: 0076_signal_lines_time_range
Revises: 0075_product_repositories
Create Date: 2026-11-20 12:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0076_signal_lines_time_range"
down_revision: str | None = "0075_product_repositories"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "ix_signal_lines_stream_time", "signal_lines", ["product", "environment", "time"]
    )


def downgrade() -> None:
    op.drop_index("ix_signal_lines_stream_time", table_name="signal_lines")
