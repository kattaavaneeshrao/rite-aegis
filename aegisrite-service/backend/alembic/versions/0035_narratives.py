"""0035_narratives

Console APIs, stories C-07 and C-08 (plan C7): health commentary and shift reports, written by
the Solution agent's model from facts, with their status when the model couldn't write them.

Revision ID: 0035_narratives
Revises: 0034_action_affects
Create Date: 2026-10-19 09:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0035_narratives"
down_revision: str | None = "0034_action_affects"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _common() -> list[sa.Column]:  # type: ignore[type-arg]
    return [
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("product", sa.String(length=32), nullable=False),
        sa.Column("environment", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("model", sa.String(length=120), nullable=True),
        sa.Column("reason", sa.String(length=300), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    ]


def upgrade() -> None:
    op.create_table(
        "health_commentary",
        *_common(),
        sa.Column("text", sa.Text(), nullable=True),
        sa.Column(
            "highlights", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
        sa.Column("facts_digest", sa.String(length=64), nullable=False),
    )
    op.create_index(
        "ix_health_commentary_env", "health_commentary", ["product", "environment", "created_at"]
    )
    op.create_table(
        "shift_reports",
        *_common(),
        sa.Column("period_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("period_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column(
            "action_items",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "facts", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column("requested_by", sa.String(length=128), nullable=True),
    )
    op.create_index(
        "ix_shift_reports_env", "shift_reports", ["product", "environment", "created_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_shift_reports_env", table_name="shift_reports")
    op.drop_table("shift_reports")
    op.drop_index("ix_health_commentary_env", table_name="health_commentary")
    op.drop_table("health_commentary")
