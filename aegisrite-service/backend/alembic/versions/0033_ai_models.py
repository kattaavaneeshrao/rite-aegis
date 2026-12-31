"""0033_ai_models

Console APIs, story M-05: the AI models an Admin sets up in the console (open-source model
servers such as vLLM, Ollama, TGI or LM Studio, OpenAI-compatible, Azure OpenAI), and which one
each agent that calls a model uses (`agents.ai_model_id`). Models no longer come from .env.

So that a new install works as before (LLM_PROVIDER=stub), one stand-in model is added and the
Detection and Solution agents are linked to it; an Admin replaces it in the console. The
stand-in is refused in production.

Revision ID: 0033_ai_models
Revises: 0032_component_probes
Create Date: 2026-10-18 20:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0033_ai_models"
down_revision: str | None = "0032_component_probes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STAND_IN_ID = "0f6a3c1e-5b7d-4e2a-9c41-8d2f7a6b0e01"


def upgrade() -> None:
    op.create_table(
        "ai_models",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.String(length=80), nullable=False, unique=True),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("base_url", sa.String(length=500), nullable=False),
        sa.Column("model", sa.String(length=120), nullable=False),
        sa.Column("api_key_sealed", sa.Text(), nullable=True),
        sa.Column("api_key_hint", sa.String(length=8), nullable=False, server_default=""),
        sa.Column("timeout_seconds", sa.Integer(), nullable=False),
        sa.Column("answer_timeout_seconds", sa.Integer(), nullable=False),
        sa.Column("max_input_chars", sa.Integer(), nullable=False),
        sa.Column("outside_network", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("structured_output", sa.String(length=16), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column(
            "last_test", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column("updated_by", sa.String(length=120), nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.add_column(
        "agents",
        sa.Column(
            "ai_model_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("ai_models.id", name="fk_agents_ai_model_id", ondelete="RESTRICT"),
            nullable=True,
        ),
    )
    op.execute(
        sa.text(
            "INSERT INTO ai_models (id, name, kind, base_url, model, timeout_seconds, "
            "answer_timeout_seconds, max_input_chars, structured_output, updated_by) VALUES "
            "(CAST(:id AS uuid), 'Stand-in (stub)', 'Stand-in (stub)', '', 'stub', 20, 40, "
            "24000, 'json_schema', 'system:migration')"
        ).bindparams(id=STAND_IN_ID)
    )
    op.execute(
        sa.text(
            "UPDATE agents SET ai_model_id = CAST(:id AS uuid) "
            "WHERE key IN ('detection', 'solution')"
        ).bindparams(id=STAND_IN_ID)
    )


def downgrade() -> None:
    op.drop_column("agents", "ai_model_id")
    op.drop_table("ai_models")
