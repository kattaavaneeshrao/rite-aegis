"""0011_action_runs

The executor (Phase 2, story 04; TRD 14.1, 6.9, Architecture 4.6):
- `action_runs`: one row per attempt to run an action, with its idempotency key, the gate's
  last decision, the product's execution id and what it reported. A partial unique index lets
  only one action at a time be live on an entity (decision E11);
- `rules.action_parameters`: how a rule fills its action's parameters, from the pack;
- feature flag `remediation.execute`: on for LOCAL_STACK only (decision E1). Execution also
  needs the environment out of Shadow, which only `python -m app.cli set-mode` does.

Revision ID: 0011_action_runs
Revises: 0010_approvals
Create Date: 2026-10-12 15:20:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0011_action_runs"
down_revision: str | None = "0010_approvals"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

EXECUTE_FLAG = {"LOCAL_STACK": True, "STALLION_PROD": False, "SUMMIT_PROD": False}


def upgrade() -> None:
    op.create_table(
        "action_runs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "incident_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "incidents.id", name="fk_action_runs_incident_id_incidents", ondelete="RESTRICT"
            ),
            nullable=False,
        ),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column(
            "approval_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "approvals.id", name="fk_action_runs_approval_id_approvals", ondelete="RESTRICT"
            ),
            nullable=True,
        ),
        sa.Column("action_code", sa.String(length=16), nullable=False),
        sa.Column("product", sa.String(length=64), nullable=False),
        sa.Column("environment", sa.String(length=32), nullable=False),
        sa.Column("entity", sa.String(length=128), nullable=False),
        sa.Column("parameters", postgresql.JSONB(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=255), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("reason", sa.String(length=64), nullable=True),
        sa.Column(
            "pre_execution_decision_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "action_decisions.id",
                name="fk_action_runs_pre_execution_decision_id_action_decisions",
                ondelete="RESTRICT",
            ),
            nullable=True,
        ),
        sa.Column("call_attempted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("execution_id", sa.String(length=128), nullable=True),
        sa.Column("token_jti", sa.String(length=64), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("detail", postgresql.JSONB(), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("idempotency_key", name="uq_action_runs_idempotency_key"),
        sa.CheckConstraint(
            "status IN ('pending', 'running', 'succeeded', 'failed', 'refused', "
            "'precondition_failed', 'abandoned')",
            name="ck_action_runs_status",
        ),
    )
    op.create_index("ix_action_runs_incident_id", "action_runs", ["incident_id"])
    op.create_index(
        "ix_action_runs_started", "action_runs", ["product", "environment", "started_at"]
    )
    op.create_index(
        "uq_action_runs_live_entity",
        "action_runs",
        ["product", "environment", "entity"],
        unique=True,
        postgresql_where=sa.text("status IN ('pending', 'running')"),
    )

    op.add_column("rules", sa.Column("action_parameters", postgresql.JSONB(), nullable=True))

    for environment, enabled in EXECUTE_FLAG.items():
        op.execute(
            sa.text(
                "INSERT INTO feature_flags (id, flag, product_id, environment_id, enabled, "
                "updated_by) "
                "SELECT gen_random_uuid(), 'remediation.execute', p.id, e.id, :enabled, "
                "'system:migration' "
                "FROM products p JOIN environments e ON e.product_id = p.id "
                "WHERE p.key = 'RITESYNC' AND e.key = :environment"
            ).bindparams(enabled=enabled, environment=environment)
        )


def downgrade() -> None:
    op.execute("DELETE FROM feature_flags WHERE flag = 'remediation.execute'")
    op.drop_column("rules", "action_parameters")
    op.drop_index("uq_action_runs_live_entity", table_name="action_runs")
    op.drop_index("ix_action_runs_started", table_name="action_runs")
    op.drop_index("ix_action_runs_incident_id", table_name="action_runs")
    op.drop_table("action_runs")
