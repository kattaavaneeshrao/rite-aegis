"""0026_solution_chat

Phase 3, story 27a (decision G36): talking an incident's solution through with the agent.

- `solution_messages`: each message of the conversation, in order: the person's (redacted) and
  the agent's, with the read-only tool steps it took (names and digests), and the solution
  version the conversation led to, so the person's inputs stay with the version they shaped.

Revision ID: 0026_solution_chat
Revises: 0025_solution_feedback
Create Date: 2026-10-16 00:30:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0026_solution_chat"
down_revision: str | None = "0025_solution_feedback"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "solution_messages",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "incident_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("incidents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("role", sa.String(8), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("tool_calls", postgresql.JSONB(), nullable=False, server_default="[]"),
        sa.Column("solution_version", sa.Integer(), nullable=True),
        sa.Column("given_by", sa.String(128), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("incident_id", "seq", name="uq_solution_messages_seq"),
        sa.CheckConstraint("role IN ('person', 'agent')", name="ck_solution_messages_role"),
    )
    op.create_index("ix_solution_messages_incident_id", "solution_messages", ["incident_id"])


def downgrade() -> None:
    op.drop_index("ix_solution_messages_incident_id", table_name="solution_messages")
    op.drop_table("solution_messages")
