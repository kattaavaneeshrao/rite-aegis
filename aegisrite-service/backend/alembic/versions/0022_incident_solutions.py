"""0022_incident_solutions

Phase 3, story 22 (decisions G21, G24 to G27): the solution step.

- `incident_solutions`: every draft of an incident's suggested solution, the latest not
  rejected shown; a rejected draft is kept for the audit (AC8);
- the Solution agent in the registry, so it can be paused in Governance like the others;
- timeline entries SOLUTION_PROPOSED and SOLUTION_REJECTED.

Revision ID: 0022_incident_solutions
Revises: 0021_ritesync_plan_actions
Create Date: 2026-10-15 18:00:00.000000

"""

import json
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0022_incident_solutions"
down_revision: str | None = "0021_ritesync_plan_actions"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

EVENT_TYPES = (
    "DETECTED",
    "DETECTION_GROUPED",
    "DECISION_RECORDED",
    "HELD",
    "RELEASED",
    "CLOSED",
    "RESOLUTION_RECORDED",
    "RESOLUTION_CATEGORISED",
    "APPROVAL_REQUESTED",
    "APPROVAL_DECIDED",
    "APPROVAL_ESCALATED",
    "APPROVAL_EXPIRED",
    "APPROVAL_CANCELLED",
    "ACTION_STARTED",
    "ACTION_SUCCEEDED",
    "ACTION_FAILED",
    "ACTION_REFUSED",
    "RESOLVED",
    "CONFIRMED",
)
NEW_EVENT_TYPES = ("SOLUTION_PROPOSED", "SOLUTION_REJECTED")
TOOLS = ["Knowledge base search and similar incidents", "The fault catalog", "The LLM gateway"]
GUARDRAILS = [
    "Recommends only the fault's own plan or what its tier allows",
    "Cites only passages it retrieved",
    "Validated outside the model; rejected twice, never shown",
    "Redaction",
    "Proposes only: runs nothing",
]


def _event_types(types: Sequence[str]) -> None:
    op.drop_constraint("ck_incident_events_type", "incident_events", type_="check")
    op.create_check_constraint(
        "ck_incident_events_type",
        "incident_events",
        f"type IN ({', '.join(repr(t) for t in types)})",
    )


def upgrade() -> None:
    op.create_table(
        "incident_solutions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "incident_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("incidents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("cause", sa.Text(), nullable=False),
        sa.Column("steps", postgresql.JSONB(), nullable=False),
        sa.Column("risks", postgresql.JSONB(), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=True),
        sa.Column("citations", postgresql.JSONB(), nullable=False),
        sa.Column("recommended_plan", postgresql.JSONB(), nullable=False),
        sa.Column("validation", postgresql.JSONB(), nullable=False),
        sa.Column("thin_evidence", sa.Boolean(), nullable=False),
        sa.Column("rejected", sa.Boolean(), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("path", sa.String(16), nullable=False),
        sa.Column("model", sa.String(128), nullable=True),
        sa.Column("latency_ms", sa.Integer(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("incident_id", "version", name="uq_incident_solutions_version"),
        sa.CheckConstraint(
            "source IN ('agent', 'catalog', 'unavailable')", name="ck_incident_solutions_source"
        ),
    )
    op.create_index("ix_incident_solutions_incident_id", "incident_solutions", ["incident_id"])
    _event_types((*EVENT_TYPES, *NEW_EVENT_TYPES))
    op.execute(
        sa.text(
            "INSERT INTO agents (id, key, name, identity, kind, autonomy_max, deployed, "
            "description, triggered_by, tools, guardrails) VALUES (gen_random_uuid(), "
            "'solution', 'Solution agent', 'aegis-solution', 'internal', 'L1', true, "
            ":description, :triggered_by, CAST(:tools AS jsonb), CAST(:guardrails AS jsonb))"
        ).bindparams(
            description=(
                "Explains an open incident and suggests its fix: the cause, steps and risks, "
                "with citations to the runbooks, catalog and past fixes, and the fault's plan. "
                "When the model is unavailable, or the agent is paused, the catalog's "
                "workaround is shown instead."
            ),
            triggered_by="An incident opening as Open, or a Suspected incident confirmed",
            tools=json.dumps(TOOLS),
            guardrails=json.dumps(GUARDRAILS),
        )
    )


def downgrade() -> None:
    op.execute(
        "DELETE FROM agent_controls "
        "WHERE agent_id IN (SELECT id FROM agents WHERE key = 'solution')"
    )
    op.execute(
        "DELETE FROM agent_steps WHERE run_id IN (SELECT r.id FROM agent_runs r "
        "JOIN agents a ON a.id = r.agent_id WHERE a.key = 'solution')"
    )
    op.execute(
        "DELETE FROM agent_runs WHERE agent_id IN (SELECT id FROM agents WHERE key = 'solution')"
    )
    op.execute("DELETE FROM agents WHERE key = 'solution'")
    op.execute(
        "DELETE FROM incident_events WHERE type IN ('SOLUTION_PROPOSED', 'SOLUTION_REJECTED')"
    )
    _event_types(EVENT_TYPES)
    op.drop_index("ix_incident_solutions_incident_id", table_name="incident_solutions")
    op.drop_table("incident_solutions")
