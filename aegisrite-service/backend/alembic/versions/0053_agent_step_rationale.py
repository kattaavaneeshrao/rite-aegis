"""0053_agent_step_rationale

Aegis v2, package B2: an agent's step keeps the model's reasoning beside its digests.
`agent_steps.rationale` is text, redacted with the shared redaction library and cut to 2,000
characters before it is stored (app.services.agent_runs.clean_rationale); null for steps with
no model answer behind them, and for every step written before this revision.

Downgrade drops the column.

Revision ID: 0053_agent_step_rationale
Revises: 0052_audit_agent
Create Date: 2026-10-29 17:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0053_agent_step_rationale"
down_revision: str | None = "0052_audit_agent"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("agent_steps", sa.Column("rationale", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("agent_steps", "rationale")
