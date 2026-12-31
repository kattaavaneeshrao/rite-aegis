"""0016_detection_candidates

Phase 3, story 08 (decisions G6, G7): candidates and the decisions made on them.

- `detection_candidates`: every candidate raised, as received from Kafka;
- `detection_decisions`: what the Detection agent or the fallback decided for it, and the
  incident opened, if any; `shadow` marks comparison-only decisions (the shadow week);
- the Detection agent in the registry, so it can be paused like any agent. It is not deployed
  yet: until story 12 every candidate is decided by the fallback.

Revision ID: 0016_detection_candidates
Revises: 0015_signal_state
Create Date: 2026-10-15 09:00:00.000000

"""

import json
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0016_detection_candidates"
down_revision: str | None = "0015_signal_state"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TOOLS = [
    "get_log_window",
    "get_metrics",
    "get_recent_changes",
    "search_rules",
    "search_past_incidents",
    "create_incident",
    "dismiss_candidate",
]
GUARDRAILS = [
    "Can only create or dismiss incidents; runs no fix",
    "Never dismisses an exact rule match (decision G8)",
    "30 s per decision, then the fallback decides",
    "Validation before an incident opens",
]


def upgrade() -> None:
    op.create_table(
        "detection_candidates",
        sa.Column("id", sa.String(length=26), primary_key=True),
        sa.Column("product", sa.String(length=32), nullable=False),
        sa.Column("environment", sa.String(length=32), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("rule_code", sa.String(length=16), nullable=True),
        sa.Column("match", sa.String(length=16), nullable=True),
        sa.Column("component", sa.String(length=128), nullable=True),
        sa.Column("entity", sa.String(length=128), nullable=True),
        sa.Column("group_key", sa.String(length=255), nullable=False),
        sa.Column("first_seen", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen", sa.DateTime(timezone=True), nullable=False),
        sa.Column("persisted_minutes", sa.Integer(), nullable=False),
        sa.Column("injected", sa.Boolean(), nullable=False),
        sa.Column("body", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("workflow_id", sa.String(length=255), nullable=False),
        sa.Column("raised_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "received_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'incident', 'dismissed', 'refused')",
            name="ck_detection_candidates_status",
        ),
    )
    op.create_index(
        "ix_detection_candidates_scope",
        "detection_candidates",
        ["product", "environment", "status", "first_seen"],
    )
    op.create_index("ix_detection_candidates_group", "detection_candidates", ["group_key"])

    op.create_table(
        "detection_decisions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("candidate_id", sa.String(length=26), nullable=False),
        sa.Column("product", sa.String(length=32), nullable=False),
        sa.Column("environment", sa.String(length=32), nullable=False),
        sa.Column("workflow_id", sa.String(length=255), nullable=False),
        sa.Column("decided_by", sa.String(length=16), nullable=False),
        sa.Column("outcome", sa.String(length=16), nullable=False),
        sa.Column("rule_code", sa.String(length=16), nullable=True),
        sa.Column("entity", sa.String(length=128), nullable=True),
        sa.Column("priority", sa.String(length=16), nullable=True),
        sa.Column("confidence", sa.Float(), nullable=True),
        sa.Column("reasoning", sa.Text(), nullable=False),
        sa.Column("fallback_reason", sa.String(length=64), nullable=True),
        sa.Column("incident_workflow_id", sa.String(length=255), nullable=True),
        sa.Column("latency_ms", sa.Integer(), nullable=False),
        sa.Column("shadow", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column(
            "decided_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "outcome IN ('known_fault', 'new_anomaly', 'noise', 'pending', 'refused')",
            name="ck_detection_decisions_outcome",
        ),
        sa.CheckConstraint(
            "decided_by IN ('agent', 'fallback')", name="ck_detection_decisions_decided_by"
        ),
    )
    op.create_index(
        "uq_detection_decisions_candidate",
        "detection_decisions",
        ["candidate_id", "shadow"],
        unique=True,
    )
    op.create_index(
        "ix_detection_decisions_decided",
        "detection_decisions",
        ["product", "environment", "decided_at"],
    )

    op.execute(
        sa.text(
            "INSERT INTO agents (id, key, name, identity, kind, autonomy_max, deployed, "
            "description, triggered_by, tools, guardrails) VALUES (gen_random_uuid(), "
            "'detection', 'Detection agent', 'aegis-detection', 'internal', 'L1', false, "
            ":description, :triggered_by, CAST(:tools AS jsonb), CAST(:guardrails AS jsonb))"
        ).bindparams(
            description=(
                "Decides whether each candidate is a known fault, a new anomaly or noise, and "
                "opens an incident, a Suspected incident or a logged dismissal. Until it is "
                "deployed, and whenever it is paused, slow or unsure, the fallback decides."
            ),
            triggered_by="The Detection workflow, for every candidate group",
            tools=json.dumps(TOOLS),
            guardrails=json.dumps(GUARDRAILS),
        )
    )


def downgrade() -> None:
    op.execute(
        "DELETE FROM agent_controls "
        "WHERE agent_id IN (SELECT id FROM agents WHERE key = 'detection')"
    )
    op.execute("DELETE FROM agents WHERE key = 'detection'")
    op.drop_index("ix_detection_decisions_decided", table_name="detection_decisions")
    op.drop_index("uq_detection_decisions_candidate", table_name="detection_decisions")
    op.drop_table("detection_decisions")
    op.drop_index("ix_detection_candidates_group", table_name="detection_candidates")
    op.drop_index("ix_detection_candidates_scope", table_name="detection_candidates")
    op.drop_table("detection_candidates")
