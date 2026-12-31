"""0052_audit_agent

Aegis v2, package B1b: a seventh agent, `audit` (Audit agent). Oversight and Audit were split on
29 Oct: Audit reviews on set intervals, and Oversight watches every decision as it happens.

- `audit` is registered live, with a model slot (the periodic review, built in B7, uses one). It
  takes over the hourly hash-chain check of the audit ledger that `oversight` ran since 0046, so
  the pauses set on `oversight` (agent_controls) move to `audit` with the check.
- `oversight` is re-carded: it watches every decision (built in B7), so it is not deployed until
  then (its card says Planned).

Left alone on purpose: `audit_blocks` are immutable, so the chain check's old actor
(`system:aegis-oversight`) stays in the ledger and the Security page's past checks keep their rows;
the model link of `oversight` stays with it.

Downgrade removes `audit`, hands its controls back to `oversight` (a scope `oversight` already has
wins), and puts back oversight's deployed flag and the 0046 card.

Revision ID: 0052_audit_agent
Revises: 0051_agent_rename
Create Date: 2026-10-29 15:00:00.000000

"""

import json
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0052_audit_agent"
down_revision: str | None = "0051_agent_rename"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

AUDIT = (
    "Audit agent",
    "aegis-audit",
    "Reviews on set intervals: every hour it checks the hash chain of the audit ledger, and "
    "periodically it reviews a sample of decisions (the periodic review is built later, in "
    "Aegis v2 package B7). A broken chain opens a critical finding on the Security page and an "
    "incident in every environment.",
    "Its schedules: the hash-chain check every hour; the periodic review of decisions (from B7)",
    [
        "The audit ledger (read-only)",
        "Security findings",
        "The incident intake",
        "The LLM gateway (for the periodic review, from B7)",
    ],
    [
        "Never changes the ledger",
        "Same intake as every detection",
        "Reviews and reports only: runs nothing",
        "Redaction",
    ],
)

# The card oversight has from this migration on: it is built in B7, so it is not deployed yet.
OVERSIGHT = (
    "Watches every decision as it happens (built in a later Aegis v2 package, B7): a model "
    "reviews each decision with its context and says whether it looks right, never in the "
    "incident's path. Planned, not deployed until then.",
    "Every decision, as it is recorded (from B7)",
    ["The decision log (read-only)", "The LLM gateway"],
    [
        "Never in an incident's critical path",
        "Reviews and flags only: changes and runs nothing",
        "Structured output",
        "Redaction",
    ],
)

# The 0046 card, for the downgrade.
OLD_OVERSIGHT = (
    "Verifies the audit ledger's hash chain every hour. A broken chain opens a critical "
    "finding on the Security page and an incident in every environment. Uses no model.",
    "Its schedule, every hour",
    ["The audit ledger (read-only)", "Security findings", "The incident intake"],
    ["No model", "Never changes the ledger", "Same intake as every detection"],
)


RETIRE_OVERSIGHT = sa.text(
    "UPDATE agents SET deployed = false, description = :description, "
    "triggered_by = :triggered_by, tools = CAST(:tools AS jsonb), "
    "guardrails = CAST(:guardrails AS jsonb), last_heartbeat_at = NULL WHERE key = 'oversight'"
)
RESTORE_OVERSIGHT = sa.text(
    "UPDATE agents SET deployed = true, description = :description, "
    "triggered_by = :triggered_by, tools = CAST(:tools AS jsonb), "
    "guardrails = CAST(:guardrails AS jsonb) WHERE key = 'oversight'"
)


def _card(statement: sa.TextClause, card: tuple[str, str, list[str], list[str]]) -> None:
    description, triggered_by, tools, guardrails = card
    op.execute(
        statement.bindparams(
            description=description,
            triggered_by=triggered_by,
            tools=json.dumps(tools),
            guardrails=json.dumps(guardrails),
        )
    )


def upgrade() -> None:
    # Plain SQL with bound values, so the migration also renders offline.
    name, identity, description, triggered_by, tools, guardrails = AUDIT
    op.execute(
        sa.text(
            "INSERT INTO agents (id, key, name, identity, kind, autonomy_max, deployed, "
            "description, triggered_by, tools, guardrails) VALUES (gen_random_uuid(), 'audit', "
            ":name, :identity, 'internal', 'L1', true, "
            ":description, :triggered_by, CAST(:tools AS jsonb), CAST(:guardrails AS jsonb))"
        ).bindparams(
            name=name,
            identity=identity,
            description=description,
            triggered_by=triggered_by,
            tools=json.dumps(tools),
            guardrails=json.dumps(guardrails),
        )
    )
    # The hourly check's pauses go with it.
    op.execute(
        "UPDATE agent_controls SET agent_id = (SELECT id FROM agents WHERE key = 'audit') "
        "WHERE agent_id = (SELECT id FROM agents WHERE key = 'oversight')"
    )
    _card(RETIRE_OVERSIGHT, OVERSIGHT)


def downgrade() -> None:
    # A scope that oversight already has again keeps oversight's; the rest move back.
    op.execute(
        "DELETE FROM agent_controls c WHERE c.agent_id = "
        "(SELECT id FROM agents WHERE key = 'audit') AND EXISTS (SELECT 1 FROM agent_controls o "
        "WHERE o.agent_id = (SELECT id FROM agents WHERE key = 'oversight') "
        "AND o.product_id IS NOT DISTINCT FROM c.product_id "
        "AND o.environment_id IS NOT DISTINCT FROM c.environment_id)"
    )
    op.execute(
        "UPDATE agent_controls SET agent_id = (SELECT id FROM agents WHERE key = 'oversight') "
        "WHERE agent_id = (SELECT id FROM agents WHERE key = 'audit')"
    )
    op.execute(
        "DELETE FROM agent_steps WHERE run_id IN "
        "(SELECT id FROM agent_runs WHERE agent_id = (SELECT id FROM agents WHERE key = 'audit'))"
    )
    op.execute(
        "DELETE FROM agent_runs WHERE agent_id = (SELECT id FROM agents WHERE key = 'audit')"
    )
    op.execute("DELETE FROM agents WHERE key = 'audit'")
    _card(RESTORE_OVERSIGHT, OLD_OVERSIGHT)
