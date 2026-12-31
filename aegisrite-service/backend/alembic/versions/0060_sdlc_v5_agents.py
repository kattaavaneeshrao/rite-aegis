"""0060_sdlc_v5_agents

SDLC v5: the service's QA stage is split in two. `sdlc_qa` becomes `sdlc_pre_qa` (it reproduces
the fault before anything is planned) and a new agent `sdlc_post_qa` verifies the deployed app.

- `agents`: the `sdlc_qa` row is renamed in place (key, name "SDLC Pre QA", identity), so the model
  an Admin linked, its pauses, runs and steps stay with it. `sdlc_post_qa` ("SDLC Post QA") is
  inserted the way 0058 inserted the others: registered, not deployed, autonomy L1, no heartbeat.

Chained after 0059 (the SDLC integration).

Downgrade deletes `sdlc_post_qa` with what refers to it (pauses, runs, steps) and renames
`sdlc_pre_qa` back to `sdlc_qa`.

Revision ID: 0060_sdlc_v5_agents
Revises: 0059_sdlc_integration
Create Date: 2026-11-11 16:00:00.000000

"""

import json
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0060_sdlc_v5_agents"
down_revision: str | None = "0059_sdlc_integration"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PRE_QA_DESCRIPTION = (
    "The first stage of the SDLC Service. Before anything is planned it tries to reproduce the "
    "fault against the running app and writes the test that does. When it cannot, the work ends "
    "as not reproducible; when the environment is at fault, it waits for a person."
)
PRE_QA_TRIGGERED_BY = "A code fix a person approved in Aegis, accepted by the SDLC Service"
OLD_QA_DESCRIPTION = (
    "The test writer of the SDLC Service. Before the Coder changes anything it writes the test "
    "that reproduces the fault, where a test can. When none can, the work goes on without one "
    "and the reason is recorded: the Code tab shows a 'not reproduced' badge."
)
OLD_QA_TRIGGERED_BY = "The Planner's change plan, when it says a test can reproduce the fault"

POST_QA_KEY = "sdlc_post_qa"
POST_QA_NAME = "SDLC Post QA"
POST_QA_IDENTITY = "aegis-sdlc-post-qa"
POST_QA_DESCRIPTION = (
    "The last stage of the SDLC Service. Once the merged change runs in the deployed app it "
    "repeats the Pre QA check against it. When the fault is gone the work item is resolved (and "
    "Oversight starts its watch); when not, the item is planned again."
)
POST_QA_TRIGGERED_BY = "The deployment check, when the app runs the merged commit"
POST_QA_TOOLS = [
    "The agent workspace's read, search and test-running tools",
    "The test runner's results",
    "The LLM gateway, through Aegis's internal endpoint",
]
POST_QA_GUARDRAILS = [
    "Proposes only: every edit passes the workspace's policy checks first",
    "A model marked fit for coding",
    "Bounded by steps, time and tokens",
    "One schema-checked action per turn",
    "Runs in the SDLC Service, never in Aegis",
]


def upgrade() -> None:
    # Plain SQL with bound values, so the migration also renders offline.
    op.execute(
        sa.text(
            "UPDATE agents SET key = 'sdlc_pre_qa', name = 'SDLC Pre QA', "
            "identity = 'aegis-sdlc-pre-qa', description = :description, "
            "triggered_by = :triggered_by WHERE key = 'sdlc_qa'"
        ).bindparams(description=PRE_QA_DESCRIPTION, triggered_by=PRE_QA_TRIGGERED_BY)
    )
    op.execute(
        sa.text(
            "INSERT INTO agents (id, key, name, identity, kind, autonomy_max, deployed, "
            "description, triggered_by, tools, guardrails) VALUES (gen_random_uuid(), "
            ":key, :name, :identity, 'internal', 'L1', false, :description, "
            ":triggered_by, CAST(:tools AS jsonb), CAST(:guardrails AS jsonb))"
        ).bindparams(
            key=POST_QA_KEY,
            name=POST_QA_NAME,
            identity=POST_QA_IDENTITY,
            description=POST_QA_DESCRIPTION,
            triggered_by=POST_QA_TRIGGERED_BY,
            tools=json.dumps(POST_QA_TOOLS),
            guardrails=json.dumps(POST_QA_GUARDRAILS),
        )
    )


def _post_qa(statement: sa.TextClause) -> None:
    """Runs `statement` with :key bound to the Post QA agent's key."""
    op.execute(statement.bindparams(key=POST_QA_KEY))


def downgrade() -> None:
    _post_qa(
        sa.text(
            "DELETE FROM agent_steps WHERE run_id IN (SELECT id FROM agent_runs "
            "WHERE agent_id IN (SELECT id FROM agents WHERE key = :key))"
        )
    )
    _post_qa(
        sa.text("DELETE FROM agent_runs WHERE agent_id IN (SELECT id FROM agents WHERE key = :key)")
    )
    _post_qa(
        sa.text(
            "DELETE FROM agent_controls WHERE agent_id IN (SELECT id FROM agents WHERE key = :key)"
        )
    )
    _post_qa(sa.text("DELETE FROM agents WHERE key = :key"))
    op.execute(
        sa.text(
            "UPDATE agents SET key = 'sdlc_qa', name = 'SDLC QA', identity = 'aegis-sdlc-qa', "
            "description = :description, triggered_by = :triggered_by WHERE key = 'sdlc_pre_qa'"
        ).bindparams(description=OLD_QA_DESCRIPTION, triggered_by=OLD_QA_TRIGGERED_BY)
    )
