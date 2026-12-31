"""0012_signal_environments

Phase 3, story 03 (decision G15): environments Aegis reads logs from are listed in .env and
registered at start-up (`python -m app.cli sync-sources`), not seeded here. They run Supervised
with their actions sent to a mock, never to the product, which this flag records:

- `environments.mock_actions`: the environment's actions go to a mock endpoint. Governance lets
  such an environment be Supervised, as it does Safe Mode ones.

Revision ID: 0012_signal_environments
Revises: 0011_action_runs
Create Date: 2026-10-14 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0012_signal_environments"
down_revision: str | None = "0011_action_runs"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "environments",
        sa.Column("mock_actions", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("environments", "mock_actions")
