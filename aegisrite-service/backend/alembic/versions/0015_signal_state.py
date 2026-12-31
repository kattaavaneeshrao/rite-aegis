"""0015_signal_state

Phase 3, story 07: what the rule-free checks learn about each product environment.

- `log_templates`: masked Drain templates seen per component, with first and last seen, so a
  "new error type" is one first seen under NEW_ERROR_LOOKBACK_HOURS ago;
- `signal_baselines`: a component's usual lines and errors per minute for each UTC hour of day,
  learned from history and kept up to date; the spike and silence checks need them.

Revision ID: 0015_signal_state
Revises: 0014_rule_detection
Create Date: 2026-10-14 19:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0015_signal_state"
down_revision: str | None = "0014_rule_detection"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "log_templates",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("product", sa.String(length=32), nullable=False),
        sa.Column("environment", sa.String(length=32), nullable=False),
        sa.Column("component", sa.String(length=128), nullable=False),
        sa.Column("template_id", sa.String(length=16), nullable=False),
        sa.Column("template", sa.Text(), nullable=False),
        sa.Column("first_seen", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen", sa.DateTime(timezone=True), nullable=False),
        sa.Column("count", sa.Integer(), nullable=False),
    )
    op.create_index(
        "uq_log_templates_key",
        "log_templates",
        ["product", "environment", "component", "template_id"],
        unique=True,
    )
    op.create_table(
        "signal_baselines",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("product", sa.String(length=32), nullable=False),
        sa.Column("environment", sa.String(length=32), nullable=False),
        sa.Column("component", sa.String(length=128), nullable=False),
        sa.Column("hour", sa.Integer(), nullable=False),
        sa.Column("lines_per_minute", sa.Float(), nullable=False),
        sa.Column("errors_per_minute", sa.Float(), nullable=False),
        sa.Column("samples", sa.Integer(), nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint("hour >= 0 AND hour <= 23", name="ck_signal_baselines_hour"),
    )
    op.create_index(
        "uq_signal_baselines_key",
        "signal_baselines",
        ["product", "environment", "component", "hour"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("uq_signal_baselines_key", table_name="signal_baselines")
    op.drop_table("signal_baselines")
    op.drop_index("uq_log_templates_key", table_name="log_templates")
    op.drop_table("log_templates")
