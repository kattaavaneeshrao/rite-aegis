"""0046_agent_roles

The agents' cards say what each does now (the user's calls, 19 Oct):
- the AI agent answers Ask Aegis (with the map setup assistant) and writes the health commentary
  and shift reports, with the model an Admin links to it; the Solution agent keeps incidents'
  explanations and fixes. It runs, so it is deployed;
- the Oversight agent verifies the audit ledger's hash chain every hour, with no model;
- the Coding agent is planned, not built (the Agents API says so).

Revision ID: 0046_agent_roles
Revises: 0045_detection_deployed
Create Date: 2026-10-19 20:00:00.000000

"""

import json
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0046_agent_roles"
down_revision: str | None = "0045_detection_deployed"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CARDS = {
    "ai": (
        "Answers Ask Aegis, including the map setup assistant, and writes each environment's "
        "health commentary and shift reports, with the model an Admin links to it. It reads "
        "only; the Solution agent explains and fixes incidents.",
        "Ask Aegis, and the commentary and shift-report schedules",
        ["Read-only Ask Aegis tools", "The LLM gateway"],
        [
            "Read-only: a map change it suggests is applied only by an Admin",
            "Caps on tool calls, tokens and time",
            "Structured output",
            "Redaction",
            "Injection screening",
        ],
    ),
    "oversight": (
        "Verifies the audit ledger's hash chain every hour. A broken chain opens a critical "
        "finding on the Security page and an incident in every environment. Uses no model.",
        "Its schedule, every hour",
        ["The audit ledger (read-only)", "Security findings", "The incident intake"],
        ["No model", "Never changes the ledger", "Same intake as every detection"],
    ),
}


def upgrade() -> None:
    # Plain SQL with bound values, so the migration also renders offline.
    for key, (description, triggered_by, tools, guardrails) in CARDS.items():
        op.execute(
            sa.text(
                "UPDATE agents SET deployed = true, description = :description, "
                "triggered_by = :triggered_by, "
                "tools = CAST(:tools AS jsonb), guardrails = CAST(:guardrails AS jsonb) "
                "WHERE key = :key"
            ).bindparams(
                description=description,
                triggered_by=triggered_by,
                tools=json.dumps(tools),
                guardrails=json.dumps(guardrails),
                key=key,
            )
        )


def downgrade() -> None:
    # The cards' text isn't put back.
    op.execute("UPDATE agents SET deployed = false WHERE key IN ('ai', 'oversight')")
