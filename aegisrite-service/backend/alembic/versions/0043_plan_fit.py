"""0043_plan_fit

Story R-01: the Remediation agent asks its model whether the plan fits the incident before the
gate is asked. Its answer is kept on the decision (`fit`), and copied onto the approval it leads
to, so the approver sees any doubt: whether it was checked, the verdict (fits or doubtful), the
reasoning and concerns, the model; or why it was skipped. The agent's card says so too.

Revision ID: 0043_plan_fit
Revises: 0042_log_settings
Create Date: 2026-10-19 14:00:00.000000

"""

import json
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0043_plan_fit"
down_revision: str | None = "0042_log_settings"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DESCRIPTION = (
    "Proposes the fault's plan for each incident: its model first checks the plan fits this "
    "incident, then the decision gate decides whether it runs, waits for a person or only "
    "records what it would do. A doubtful plan always waits for a person."
)
TOOLS = ["The fault's plan from the Catalog", "The LLM gateway", "The decision gate"]
GUARDRAILS = [
    "Proposes only the fault's own plan; never chooses an action",
    "A doubtful plan waits for a person; the check never loosens a decision",
    "Decision gate before every action",
    "Action allow-list",
    "Autonomy limits",
    "Entity lock",
    "Without a model, proposes as the rules say",
]


def upgrade() -> None:
    op.add_column("action_decisions", sa.Column("fit", postgresql.JSONB(), nullable=True))
    op.add_column("approvals", sa.Column("fit", postgresql.JSONB(), nullable=True))
    # Its card says what it does now (it still read "In Phase 1 ..."). Plain SQL with bound
    # values, so the migration also renders offline.
    op.execute(
        sa.text(
            "UPDATE agents SET description = :description, "
            "tools = CAST(:tools AS jsonb), guardrails = CAST(:guardrails AS jsonb) "
            "WHERE key = 'remediation'"
        ).bindparams(
            description=DESCRIPTION, tools=json.dumps(TOOLS), guardrails=json.dumps(GUARDRAILS)
        )
    )


def downgrade() -> None:
    # The card's text isn't put back; the columns go.
    op.drop_column("approvals", "fit")
    op.drop_column("action_decisions", "fit")
