"""0034_action_affects

Console APIs, story M-09: each action says which kinds of box on the System Map it changes
(`affects`, from the pack's actions.yaml), so an approval shows which of the environment's boxes
it touches. Filled in by the next pack sync.

Revision ID: 0034_action_affects
Revises: 0033_ai_models
Create Date: 2026-10-18 22:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0034_action_affects"
down_revision: str | None = "0033_ai_models"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "actions",
        sa.Column(
            "affects",
            postgresql.ARRAY(sa.String(length=16)),
            nullable=False,
            server_default=sa.text("'{}'::varchar(16)[]"),
        ),
    )


def downgrade() -> None:
    op.drop_column("actions", "affects")
