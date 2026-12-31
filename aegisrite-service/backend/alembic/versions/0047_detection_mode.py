"""0047_detection_mode

Each environment's Detection agent mode, set by an Admin on the agent's card (the user's call,
19 Oct): off (the fallback decides alone), shadow (the agent decides and is recorded beside the
fallback, which acts) or live (the agent acts). It was .env's DETECTION_AGENT_MODE, one value
for every environment; every environment starts in shadow, as that was.

Revision ID: 0047_detection_mode
Revises: 0046_agent_roles
Create Date: 2026-10-19 21:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0047_detection_mode"
down_revision: str | None = "0046_agent_roles"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "environments",
        sa.Column("detection_mode", sa.String(length=8), nullable=False, server_default="shadow"),
    )
    op.create_check_constraint(
        "ck_environments_detection_mode",
        "environments",
        "detection_mode IN ('off', 'shadow', 'live')",
    )


def downgrade() -> None:
    op.drop_constraint("ck_environments_detection_mode", "environments", type_="check")
    op.drop_column("environments", "detection_mode")
