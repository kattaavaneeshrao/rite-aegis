"""0028_signal_lines

Console APIs, story C-02 (plan C2): recent normalised lines for the console's log stream.

The signals service writes every normalised (already redacted) line here and prunes those older
than SIGNAL_LINES_RETENTION_HOURS. Ids are the signals' ULIDs, so `after_id` pages in time order.

Revision ID: 0028_signal_lines
Revises: 0027_manual_fix
Create Date: 2026-10-17 20:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0028_signal_lines"
down_revision: str | None = "0027_manual_fix"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "signal_lines",
        sa.Column("id", sa.String(length=26), primary_key=True),
        sa.Column("product", sa.String(length=32), nullable=False),
        sa.Column("environment", sa.String(length=32), nullable=False),
        sa.Column("component", sa.String(length=128), nullable=False),
        sa.Column("level", sa.String(length=16), nullable=True),
        sa.Column("time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("entity", sa.String(length=128), nullable=True),
        sa.Column("request_id", sa.String(length=128), nullable=True),
        sa.Column("text", sa.Text(), nullable=False),
    )
    op.create_index("ix_signal_lines_stream", "signal_lines", ["product", "environment", "id"])
    op.create_index("ix_signal_lines_time", "signal_lines", ["time"])


def downgrade() -> None:
    op.drop_index("ix_signal_lines_time", table_name="signal_lines")
    op.drop_index("ix_signal_lines_stream", table_name="signal_lines")
    op.drop_table("signal_lines")
