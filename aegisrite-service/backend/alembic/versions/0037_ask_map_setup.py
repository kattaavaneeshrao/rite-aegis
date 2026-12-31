"""0037_ask_map_setup

Console APIs, story C-11: Ask Aegis helps an Admin set up an environment's System Map. A
conversation has a mode (operate, or map_setup); an answer may carry proposed changes to the
map's draft, which the Admin applies one at a time.

Revision ID: 0037_ask_map_setup
Revises: 0036_ask_aegis
Create Date: 2026-10-18 16:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0037_ask_map_setup"
down_revision: str | None = "0036_ask_aegis"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "ask_conversations",
        sa.Column("mode", sa.String(length=16), nullable=False, server_default="operate"),
    )
    op.create_check_constraint(
        "ck_ask_conversations_mode", "ask_conversations", "mode IN ('operate', 'map_setup')"
    )
    op.add_column(
        "ask_messages",
        sa.Column(
            "proposals", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
    )


def downgrade() -> None:
    op.drop_column("ask_messages", "proposals")
    op.drop_constraint("ck_ask_conversations_mode", "ask_conversations", type_="check")
    op.drop_column("ask_conversations", "mode")
