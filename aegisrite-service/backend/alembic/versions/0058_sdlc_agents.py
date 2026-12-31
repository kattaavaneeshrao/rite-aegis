"""0058_sdlc_agents

SDLC Service integration, story S2: the four stage agents of the SDLC Service are registered, and
a model can be marked fit for coding.

- `agents`: `sdlc_planner`, `sdlc_qa`, `sdlc_coder` and `sdlc_reviewer` ("SDLC Planner", "SDLC QA",
  "SDLC Coder", "SDLC Reviewer"), cards written from the SDLC Service architecture v7 (29 Oct
  2026). They run in the SDLC Service, not in Aegis's worker, so they are registered not deployed
  (status Planned) until the service is wired into the stack (story S10), and they have no
  heartbeat. Each calls a model, which an Admin links like any other agent's.
- `ai_models.fit_for_coding`: false for every model that exists; an Admin marks the ones fit to
  plan, write tests and write code. Only such a model can be linked to the Planner, QA and Coder
  (enforced in `app.ai.models`, not in the database, so the error can say what to do).

Chained after 0057 (Oversight and Audit, B7).

Downgrade deletes the four agents with what refers to them (their pauses, runs and steps; the
ledger blocks that recorded their model links stay: the ledger is immutable) and drops the column.

Revision ID: 0058_sdlc_agents
Revises: 0057_oversight_audit
Create Date: 2026-11-03 10:00:00.000000

"""

import json
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0058_sdlc_agents"
down_revision: str | None = "0057_oversight_audit"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KEYS = ("sdlc_planner", "sdlc_qa", "sdlc_coder", "sdlc_reviewer")

# key -> (name, identity, description, triggered_by, tools, guardrails)
AGENTS: dict[str, tuple[str, str, str, str, list[str], list[str]]] = {
    "sdlc_planner": (
        "SDLC Planner",
        "aegis-sdlc-planner",
        "The first stage of the SDLC Service, which turns a code fix a person approved into a "
        "tested GitHub pull request. It reads the repository's structure, writes the change plan "
        "and says whether a test can reproduce the fault. It proposes only: the service's "
        "orchestrator decides every move to the next stage.",
        "A code fix a person approved in Aegis, accepted by the SDLC Service",
        [
            "The agent workspace's read-only tools (read file, search)",
            "The incident, diagnosis and plan from Aegis (read-only, redacted)",
            "The LLM gateway, through Aegis's internal endpoint",
        ],
        [
            "Proposes only: the orchestrator owns every gate",
            "A model marked fit for coding",
            "Bounded by steps, time and tokens",
            "One schema-checked action per turn",
            "Redaction and prompt-injection screening of what it reads",
            "Runs in the SDLC Service, never in Aegis",
        ],
    ),
    "sdlc_qa": (
        "SDLC QA",
        "aegis-sdlc-qa",
        "The test writer of the SDLC Service. Before the Coder changes anything it writes the test "
        "that reproduces the fault, where a test can. When none can, the work goes on without one "
        "and the reason is recorded: the Code tab shows a 'not reproduced' badge.",
        "The Planner's change plan, when it says a test can reproduce the fault",
        [
            "The agent workspace's read, search and test-writing tools",
            "The test runner's results",
            "The LLM gateway, through Aegis's internal endpoint",
        ],
        [
            "Proposes only: every edit passes the workspace's policy checks first",
            "A model marked fit for coding",
            "Bounded by steps, time and tokens",
            "One schema-checked action per turn",
            "Runs in the SDLC Service, never in Aegis",
        ],
    ),
    "sdlc_coder": (
        "SDLC Coder",
        "aegis-sdlc-coder",
        "The coder of the SDLC Service. In a loop it reads the code, proposes edits and runs the "
        "tests, in rounds (at most 3 in all: failed tests, scanner or review blockers, red CI and "
        "changes a person requests in Aegis each start a new round). Every edit is checked before "
        "it is written: no protected paths, no secrets, no weakened or deleted tests, a cap on "
        "files and lines. It never merges.",
        "The reproduction test (or its absence), or a new round after a failure or requested "
        "changes",
        [
            "The agent workspace's read, search and edit tools",
            "The test runner's results",
            "The LLM gateway, through Aegis's internal endpoint",
        ],
        [
            "Proposes only: a refused edit comes back as data, and uses no round",
            "A model marked fit for coding",
            "Bounded by steps, time and tokens",
            "Branches and pull requests only: never merges, never deploys",
            "One schema-checked action per turn",
            "Runs in the SDLC Service, never in Aegis",
        ],
    ),
    "sdlc_reviewer": (
        "SDLC Reviewer",
        "aegis-sdlc-reviewer",
        "The reviewer of the SDLC Service. It reads the change, the tests and the scanners' "
        "results and lists findings, never approving: a person reviews in Aegis and merges on "
        "GitHub. It must use a different model from the Coder, so one model does not check its "
        "own work.",
        "The Coder's change, after the tests and scanners pass",
        [
            "The agent workspace's read-only tools",
            "The diff, test results and scanners' findings",
            "The LLM gateway, through Aegis's internal endpoint",
        ],
        [
            "Findings only: never approves, edits or merges",
            "A model different from the Coder's",
            "Bounded by steps, time and tokens",
            "One schema-checked action per turn",
            "Runs in the SDLC Service, never in Aegis",
        ],
    ),
}


def upgrade() -> None:
    op.add_column(
        "ai_models",
        sa.Column("fit_for_coding", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    # Plain SQL with bound values, so the migration also renders offline.
    for key, (name, identity, description, triggered_by, tools, guardrails) in AGENTS.items():
        op.execute(
            sa.text(
                "INSERT INTO agents (id, key, name, identity, kind, autonomy_max, deployed, "
                "description, triggered_by, tools, guardrails) VALUES (gen_random_uuid(), "
                ":key, :name, :identity, 'internal', 'L1', false, "
                ":description, :triggered_by, CAST(:tools AS jsonb), CAST(:guardrails AS jsonb))"
            ).bindparams(
                key=key,
                name=name,
                identity=identity,
                description=description,
                triggered_by=triggered_by,
                tools=json.dumps(tools),
                guardrails=json.dumps(guardrails),
            )
        )


def _sdlc(statement: sa.TextClause) -> None:
    """Runs `statement` with :keys bound to the four SDLC agents' keys."""
    op.execute(statement.bindparams(sa.bindparam("keys", list(KEYS), expanding=True)))


def downgrade() -> None:
    _sdlc(
        sa.text(
            "DELETE FROM agent_steps WHERE run_id IN (SELECT id FROM agent_runs "
            "WHERE agent_id IN (SELECT id FROM agents WHERE key IN :keys))"
        )
    )
    _sdlc(
        sa.text(
            "DELETE FROM agent_runs WHERE agent_id IN (SELECT id FROM agents WHERE key IN :keys)"
        )
    )
    _sdlc(
        sa.text(
            "DELETE FROM agent_controls WHERE agent_id IN "
            "(SELECT id FROM agents WHERE key IN :keys)"
        )
    )
    _sdlc(sa.text("DELETE FROM agents WHERE key IN :keys"))
    op.drop_column("ai_models", "fit_for_coding")
