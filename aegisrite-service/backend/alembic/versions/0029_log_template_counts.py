"""0029_log_template_counts

Console APIs, story C-03 (plan C3): lines per warn/error log template per UTC hour, so the
console's Log Patterns view can say which patterns are new or rising against their normal.

Revision ID: 0029_log_template_counts
Revises: 0028_signal_lines
Create Date: 2026-10-17 21:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0029_log_template_counts"
down_revision: str | None = "0028_signal_lines"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "log_template_counts",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("product", sa.String(length=32), nullable=False),
        sa.Column("environment", sa.String(length=32), nullable=False),
        sa.Column("component", sa.String(length=128), nullable=False),
        sa.Column("template_id", sa.String(length=16), nullable=False),
        sa.Column("hour", sa.DateTime(timezone=True), nullable=False),
        sa.Column("template", sa.Text(), nullable=False),
        sa.Column("count", sa.Integer(), nullable=False),
    )
    op.create_index(
        "uq_log_template_counts_key",
        "log_template_counts",
        ["product", "environment", "component", "template_id", "hour"],
        unique=True,
    )
    op.create_index(
        "ix_log_template_counts_env_hour",
        "log_template_counts",
        ["product", "environment", "hour"],
    )


def downgrade() -> None:
    op.drop_index("ix_log_template_counts_env_hour", table_name="log_template_counts")
    op.drop_index("uq_log_template_counts_key", table_name="log_template_counts")
    op.drop_table("log_template_counts")
