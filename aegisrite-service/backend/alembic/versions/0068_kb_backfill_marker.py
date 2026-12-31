"""0068_kb_backfill_marker

`kb_backfill_markers`: one row per past incident the knowledge-base backfill wrote, so running it
again skips it.

Downgrade: the table is dropped.
Chained after 0067_llm_calls_usage.

Revision ID: 0068_kb_backfill_marker
Revises: 0067_llm_calls_usage
Create Date: 2026-11-12 14:30:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0068_kb_backfill_marker"
down_revision: str | None = "0067_llm_calls_usage"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "kb_backfill_markers",
        sa.Column("incident_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("fix_id", sa.String(128), nullable=False),
        sa.Column("written_by", sa.String(128), nullable=False),
        sa.Column(
            "written_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )


def downgrade() -> None:
    op.drop_table("kb_backfill_markers")
