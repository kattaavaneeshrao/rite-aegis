"""0007_agents_and_decisions

The remediation agent in Shadow (Phase 1, story 05):
- `agents`: the agent registry, seeded with the four agents of Architecture 4.3; only the
  remediation agent is deployed in Phase 1;
- `agent_controls`: pauses, forced shadow, allow-lists and limits per scope, seeded with
  A01 allowed for the remediation agent on RiteSync (editing arrives in P3);
- `killswitch_state`: the single kill switch, seeded off;
- `agent_runs` and `agent_steps`: run history (TRD 6.8);
- `action_decisions`: every gate decision with its full input, the shadow log (BR-GOV-06);
- feature flag `remediation.propose`: on for LOCAL_STACK only.

Revision ID: 0007_agents_and_decisions
Revises: 0006_incident_lifecycle
Create Date: 2026-10-12 11:00:00.000000

"""
import json
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0007_agents_and_decisions"
down_revision: str | None = "0006_incident_lifecycle"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# key, name, identity, kind, autonomy_max, deployed, description, triggered_by, tools, guardrails
AGENTS = [
    (
        "remediation",
        "Remediation agent",
        "aegis-remediation",
        "internal",
        "L3",
        True,
        "Proposes the mapped action for each incident and asks the decision gate. In Phase 1 "
        "it only records what it would do; it runs allow-listed actions from Phase 2.",
        "The incident workflow, for every incident whose rule maps to an action",
        ["Product action endpoints (from Phase 2)"],
        ["Decision gate before every action", "Action allow-list", "Autonomy limits",
         "Entity lock (from Phase 2)"],
    ),
    (
        "ai",
        "AI agent",
        "aegis-ai",
        "internal",
        "L1",
        False,
        "Commentary, Ask Aegis and fix suggestions from the on-premises model. It proposes "
        "only, and the oversight agent checks every output.",
        "Workflow activities, schedules and chat (from Phase 5)",
        ["Read-only tool registry (MCP)"],
        ["Caps on tool calls, tokens and time", "Structured output", "Redaction",
         "Injection screening", "No write tools"],
    ),
    (
        "oversight",
        "Oversight agent",
        "aegis-oversight",
        "internal",
        "L2",
        False,
        "Checks every AI proposal and verifies the audit chain hourly. Uses no model.",
        "Every AI proposal; an hourly audit-chain check (from Phase 5)",
        ["Audit store", "Proposal store"],
        ["No model", "Read-only except verdicts"],
    ),
    (
        "coding",
        "Coding agent",
        "coding-agent service principal",
        "external",
        "L1",
        False,
        "Turns approved code-fix hand-offs into merge requests. It never merges or deploys.",
        "An approved fix request (from Phase 7)",
        ["Its repositories", "Jira"],
        ["Protected paths", "Maximum open merge requests", "No merge or deploy"],
    ),
]
EMPTY_LIMITS = {"per_hour": None, "per_action_entities": None, "windows": [], "freezes": []}
# Flag remediation.propose per RiteSync environment: Shadow proposals start in LOCAL_STACK.
PROPOSE_FLAG = {"LOCAL_STACK": True, "STALLION_PROD": False, "SUMMIT_PROD": False}


def _timestamps() -> list[sa.Column[Any]]:
    return [
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    ]


def _uuid_pk() -> sa.Column[Any]:
    return sa.Column(
        "id",
        postgresql.UUID(as_uuid=True),
        primary_key=True,
        nullable=False,
        server_default=sa.text("gen_random_uuid()"),
    )


def upgrade() -> None:
    op.create_table(
        "agents",
        _uuid_pk(),
        sa.Column("key", sa.String(length=32), nullable=False, unique=True),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("identity", sa.String(length=128), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("autonomy_max", sa.String(length=2), nullable=False),
        sa.Column("deployed", sa.Boolean(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("triggered_by", sa.Text(), nullable=False),
        sa.Column("tools", postgresql.JSONB(), nullable=False),
        sa.Column("guardrails", postgresql.JSONB(), nullable=False),
        sa.Column("last_heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        *_timestamps(),
        sa.CheckConstraint("kind IN ('internal', 'external')", name="ck_agents_kind"),
        sa.CheckConstraint("autonomy_max IN ('L0', 'L1', 'L2', 'L3')", name="ck_agents_autonomy"),
    )

    op.create_table(
        "agent_controls",
        _uuid_pk(),
        sa.Column(
            "agent_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "agents.id", name="fk_agent_controls_agent_id_agents", ondelete="CASCADE"
            ),
            nullable=False,
        ),
        sa.Column(
            "product_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "products.id", name="fk_agent_controls_product_id_products", ondelete="CASCADE"
            ),
            nullable=True,
        ),
        sa.Column(
            "environment_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "environments.id",
                name="fk_agent_controls_environment_id_environments",
                ondelete="CASCADE",
            ),
            nullable=True,
        ),
        sa.Column("paused", sa.Boolean(), nullable=False),
        sa.Column("forced_shadow", sa.Boolean(), nullable=False),
        sa.Column("allow_list", postgresql.ARRAY(sa.String(length=16)), nullable=False),
        sa.Column("limits", postgresql.JSONB(), nullable=False),
        sa.Column("updated_by", sa.String(length=128), nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index(
        "uq_agent_controls_scope",
        "agent_controls",
        ["agent_id", "product_id", "environment_id"],
        unique=True,
        postgresql_nulls_not_distinct=True,
    )

    op.create_table(
        "killswitch_state",
        sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
        sa.Column("on", sa.Boolean(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("changed_by", sa.String(length=128), nullable=False),
        sa.Column(
            "changed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint("id = 1", name="ck_killswitch_state_single_row"),
    )

    op.create_table(
        "agent_runs",
        _uuid_pk(),
        sa.Column(
            "agent_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("agents.id", name="fk_agent_runs_agent_id_agents", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("capability", sa.String(length=32), nullable=False),
        sa.Column("product", sa.String(length=64), nullable=False),
        sa.Column("environment", sa.String(length=32), nullable=False),
        sa.Column(
            "incident_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "incidents.id", name="fk_agent_runs_incident_id_incidents", ondelete="RESTRICT"
            ),
            nullable=True,
        ),
        sa.Column("workflow_id", sa.String(length=255), nullable=False),
        sa.Column("trigger", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("outcome", sa.String(length=32), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("trace_id", sa.String(length=32), nullable=True),
        sa.CheckConstraint("status IN ('completed', 'failed')", name="ck_agent_runs_status"),
    )
    op.create_index("ix_agent_runs_agent_started", "agent_runs", ["agent_id", "started_at"])

    op.create_table(
        "agent_steps",
        _uuid_pk(),
        sa.Column(
            "run_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "agent_runs.id", name="fk_agent_steps_run_id_agent_runs", ondelete="CASCADE"
            ),
            nullable=False,
        ),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("step_type", sa.String(length=32), nullable=False),
        sa.Column("input_digest", sa.String(length=64), nullable=True),
        sa.Column("output_digest", sa.String(length=64), nullable=True),
        sa.Column("latency_ms", sa.Integer(), nullable=False),
        sa.Column("policy_outcome", sa.String(length=32), nullable=True),
    )

    op.create_table(
        "action_decisions",
        _uuid_pk(),
        sa.Column(
            "incident_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "incidents.id",
                name="fk_action_decisions_incident_id_incidents",
                ondelete="RESTRICT",
            ),
            nullable=False,
        ),
        sa.Column("decision_seq", sa.Integer(), nullable=False),
        sa.Column("agent_key", sa.String(length=32), nullable=False),
        sa.Column("action_code", sa.String(length=16), nullable=True),
        sa.Column("entity", sa.String(length=128), nullable=False),
        sa.Column("phase", sa.String(length=16), nullable=False),
        sa.Column("outcome", sa.String(length=16), nullable=False),
        sa.Column("check_no", sa.Integer(), nullable=False),
        sa.Column("reason", sa.String(length=64), nullable=False),
        sa.Column("would_be_outcome", sa.String(length=16), nullable=True),
        sa.Column("would_be_check", sa.Integer(), nullable=True),
        sa.Column("would_be_reason", sa.String(length=64), nullable=True),
        sa.Column("policy_version", sa.String(length=32), nullable=False),
        sa.Column("input", postgresql.JSONB(), nullable=True),
        sa.Column("input_digest", sa.String(length=64), nullable=True),
        sa.Column("evaluated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("latency_ms", sa.Integer(), nullable=False),
        sa.UniqueConstraint(
            "incident_id", "decision_seq", name="uq_action_decisions_incident_seq"
        ),
        sa.CheckConstraint(
            "outcome IN ('HOLD', 'SHADOW', 'NEEDS_APPROVAL', 'NO_ACTION', 'RUN')",
            name="ck_action_decisions_outcome",
        ),
        sa.CheckConstraint(
            "phase IN ('proposal', 'pre_execution')", name="ck_action_decisions_phase"
        ),
    )

    # Plain SQL with JSON text cast to jsonb, so the migration also renders offline (--sql).
    for (key, name, identity, kind, autonomy, deployed, description, triggered_by, tools,
         guardrails) in AGENTS:
        op.execute(
            sa.text(
                "INSERT INTO agents (key, name, identity, kind, autonomy_max, deployed, "
                "description, triggered_by, tools, guardrails) VALUES (:key, :name, :identity, "
                ":kind, :autonomy, :deployed, :description, :triggered_by, "
                "CAST(:tools AS jsonb), CAST(:guardrails AS jsonb))"
            ).bindparams(
                key=key,
                name=name,
                identity=identity,
                kind=kind,
                autonomy=autonomy,
                deployed=deployed,
                description=description,
                triggered_by=triggered_by,
                tools=json.dumps(tools),
                guardrails=json.dumps(guardrails),
            )
        )

    op.execute(
        sa.text(
            "INSERT INTO agent_controls "
            "(agent_id, product_id, environment_id, paused, forced_shadow, allow_list, limits, "
            "updated_by) "
            "SELECT a.id, p.id, NULL, false, false, ARRAY['A01']::varchar(16)[], "
            "CAST(:limits AS jsonb), 'system:migration' "
            "FROM agents a, products p WHERE a.key = 'remediation' AND p.key = 'RITESYNC'"
        ).bindparams(limits=json.dumps(EMPTY_LIMITS))
    )
    op.execute(
        "INSERT INTO killswitch_state (id, \"on\", reason, changed_by) "
        "VALUES (1, false, 'Initial state', 'system:migration')"
    )
    for environment, enabled in PROPOSE_FLAG.items():
        op.execute(
            sa.text(
                "INSERT INTO feature_flags (id, flag, product_id, environment_id, enabled, "
                "updated_by) "
                "SELECT gen_random_uuid(), 'remediation.propose', p.id, e.id, :enabled, "
                "'system:migration' "
                "FROM products p JOIN environments e ON e.product_id = p.id "
                "WHERE p.key = 'RITESYNC' AND e.key = :environment"
            ).bindparams(enabled=enabled, environment=environment)
        )


def downgrade() -> None:
    op.execute("DELETE FROM feature_flags WHERE flag = 'remediation.propose'")
    op.drop_table("action_decisions")
    op.drop_table("agent_steps")
    op.drop_index("ix_agent_runs_agent_started", table_name="agent_runs")
    op.drop_table("agent_runs")
    op.drop_table("killswitch_state")
    op.drop_index("uq_agent_controls_scope", table_name="agent_controls")
    op.drop_table("agent_controls")
    op.drop_table("agents")
