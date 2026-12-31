"""0051_agent_rename

Aegis v2, package B1: the agents are renamed to the six-agent flow (the user's call, 29 Oct):
detection -> detect, solution -> diagnose, remediation -> planning, ai -> assistant; oversight
and coding keep their keys; a new agent, verify, is registered as planned (not deployed) until its
package builds it. Their cards say what each does now.

Every table that points at an agent does it by `agent_id` (controls with their pauses, forced
shadow and allow-lists, runs and steps, the model link), so re-keying the `agents` rows carries
them all. The feature flags `remediation.propose` and `remediation.execute` become
`planning.propose` and `planning.execute`. Left alone on purpose:
- `audit_blocks`: immutable, so the old actors (`system:aegis-remediation`, ...) stay in the ledger;
- `action_decisions.agent_key` of decisions already recorded: history is read through
  app.core.agent_keys.canonical_agent_key, so an old row shows under the new name.

Downgrade puts the keys, names, identities and flags back, removes verify, and gives the decisions
recorded since the upgrade their old key. The cards' text is not put back (as in 0046).

Revision ID: 0051_agent_rename
Revises: 0050_notification_deliveries
Create Date: 2026-10-29 12:00:00.000000

"""

import json
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0051_agent_rename"
down_revision: str | None = "0050_notification_deliveries"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# old key, new key, new name, new identity
RENAMES = (
    ("detection", "detect", "Detect agent", "aegis-detect"),
    ("solution", "diagnose", "Diagnose agent", "aegis-diagnose"),
    ("remediation", "planning", "Planning agent", "aegis-planning"),
    ("ai", "assistant", "Assistant agent", "aegis-assistant"),
)
# The names and identities the agents had before, for the downgrade.
OLD_CARDS = {
    "detection": ("Detection agent", "aegis-detection"),
    "solution": ("Solution agent", "aegis-solution"),
    "remediation": ("Remediation agent", "aegis-remediation"),
    "ai": ("AI agent", "aegis-ai"),
}
FLAGS = (
    ("remediation.propose", "planning.propose"),
    ("remediation.execute", "planning.execute"),
)

# key -> (description, triggered_by, tools, guardrails): the cards that change with the roles.
CARDS: dict[str, tuple[str, str, list[str], list[str]]] = {
    "diagnose": (
        "Explains each open incident and investigates it read-only: the cause, steps and risks, "
        "with citations to the runbooks, catalog and past fixes, and the fault's plan. Talks an "
        "incident through with a person in its chat. When the model is unavailable, or the agent "
        "is paused, the catalog's workaround is shown instead.",
        "An incident opening as Open, or a Suspected incident confirmed; a person's chat message",
        [
            "Knowledge base search and similar incidents",
            "The fault catalog",
            "Read-only investigation tools",
            "The LLM gateway",
        ],
        [
            "Investigates read-only: changes nothing in the application",
            "Recommends only the fault's own plan or what its tier allows",
            "Cites only passages it retrieved",
            "Validated outside the model; rejected twice, never shown",
            "Redaction",
            "Proposes only: runs nothing",
        ],
    ),
    "planning": (
        "Proposes a plan for each incident from the actions allowed to run for the application, "
        "and its model scores how well the plan fits this incident; then the decision gate "
        "decides whether it runs, waits for a person or only records what it would do. A "
        "doubtful plan always waits for a person.",
        "The incident workflow, for every incident whose rule maps to an action",
        ["The application's allowed actions", "The LLM gateway", "The decision gate"],
        [
            "Proposes only actions on the application's allow-list",
            "A doubtful plan waits for a person; the check never loosens a decision",
            "Decision gate before every action",
            "Autonomy limits",
            "Entity lock",
            "Without a model, proposes as the rules say",
        ],
    ),
    "assistant": (
        "Answers Ask Aegis, including help setting up a System Map, and writes each "
        "environment's health commentary and shift reports, with the model an Admin links to "
        "it. It reads only; the Diagnose agent explains incidents.",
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
}

VERIFY = (
    "Verify agent",
    "aegis-verify",
    "Planned, not built yet. After a fix has run it will read the same evidence again and say, "
    "with its model, whether the fault is gone. A first failure goes back to the Diagnose "
    "agent; a second waits for people.",
    "A fix finishing (from the Aegis v2 build)",
    ["Read-only signal and log reads", "The LLM gateway"],
    [
        "Read-only: runs nothing",
        "Structured output",
        "Redaction",
        "A second failure waits for people",
    ],
)


RENAME = sa.text(
    "UPDATE agents SET key = :to_key, name = :name, identity = :identity WHERE key = :from_key"
)
CARD = sa.text(
    "UPDATE agents SET description = :description, triggered_by = :triggered_by, "
    "tools = CAST(:tools AS jsonb), guardrails = CAST(:guardrails AS jsonb) WHERE key = :key"
)
FLAG = sa.text("UPDATE feature_flags SET flag = :to_flag WHERE flag = :from_flag")


def upgrade() -> None:
    # Plain SQL with bound values, so the migration also renders offline.
    for old, new, name, identity in RENAMES:
        op.execute(RENAME.bindparams(to_key=new, name=name, identity=identity, from_key=old))
    for new, (description, triggered_by, tools, guardrails) in CARDS.items():
        op.execute(
            CARD.bindparams(
                description=description,
                triggered_by=triggered_by,
                tools=json.dumps(tools),
                guardrails=json.dumps(guardrails),
                key=new,
            )
        )
    for old_flag, new_flag in FLAGS:
        op.execute(FLAG.bindparams(to_flag=new_flag, from_flag=old_flag))
    name, identity, description, triggered_by, tools, guardrails = VERIFY
    op.execute(
        sa.text(
            "INSERT INTO agents (id, key, name, identity, kind, autonomy_max, deployed, "
            "description, triggered_by, tools, guardrails) VALUES (gen_random_uuid(), 'verify', "
            ":name, :identity, 'internal', 'L1', false, "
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


def downgrade() -> None:
    op.execute(
        "DELETE FROM agent_steps WHERE run_id IN "
        "(SELECT id FROM agent_runs WHERE agent_id IN "
        "(SELECT id FROM agents WHERE key = 'verify'))"
    )
    op.execute(
        "DELETE FROM agent_runs WHERE agent_id IN (SELECT id FROM agents WHERE key = 'verify')"
    )
    op.execute(
        "DELETE FROM agent_controls WHERE agent_id IN (SELECT id FROM agents WHERE key = 'verify')"
    )
    op.execute("DELETE FROM agents WHERE key = 'verify'")
    for old_flag, new_flag in FLAGS:
        op.execute(FLAG.bindparams(to_flag=old_flag, from_flag=new_flag))
    for old, new, _name, _identity in RENAMES:
        name, identity = OLD_CARDS[old]
        op.execute(RENAME.bindparams(to_key=old, name=name, identity=identity, from_key=new))
        # Decisions recorded since the upgrade carry the new key.
        op.execute(
            sa.text(
                "UPDATE action_decisions SET agent_key = :to_key WHERE agent_key = :from_key"
            ).bindparams(to_key=old, from_key=new)
        )
