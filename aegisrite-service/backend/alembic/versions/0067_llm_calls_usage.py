"""0067_llm_calls_usage

`llm_calls`: one row per model call an agent made (agent, provider and model id, tokens, time, and
the incident and app it was for), so an incident's usage and an app's monthly total can be shown.
No prompt or answer text is kept.

Downgrade: the table is dropped.
Chained after 0064_db_sample_own_sessions.

Revision ID: 0067_llm_calls_usage
Revises: 0066_app_settings_overrides
Create Date: 2026-11-12 14:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0067_llm_calls_usage"
down_revision: str | None = "0066_app_settings_overrides"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "llm_calls",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("agent_key", sa.String(64), nullable=False),
        sa.Column("incident_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("product", sa.String(64), nullable=True),
        sa.Column("provider", sa.String(32), nullable=False, server_default=""),
        sa.Column("model", sa.String(120), nullable=False, server_default=""),
        sa.Column("task", sa.String(64), nullable=False, server_default=""),
        sa.Column("outcome", sa.String(32), nullable=False, server_default="ok"),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column("latency_ms", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index("ix_llm_calls_incident", "llm_calls", ["incident_id"])
    op.create_index("ix_llm_calls_product_created", "llm_calls", ["product", "created_at"])


def downgrade() -> None:
    op.drop_table("llm_calls")
