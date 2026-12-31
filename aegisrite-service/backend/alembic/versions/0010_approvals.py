"""0010_approvals

Approvals (Phase 2, story 03; BRD 6.5, TRD 6.3):
- `approvals`: one request per action needing a person's approval, with the exact call, the
  live precondition result, who may not decide it, and when it escalates and expires;
- incidents gain the outcomes and close reasons of approval and execution;
- timelines gain the approval and action entries;
- proposal decisions stay unique per incident and number; pre-execution decisions (the gate's
  last check before a call) are numbered by action attempt and may repeat on retries.

Downgrade maps the new outcomes and close reasons back to P1 values and deletes the new
timeline entries.

Revision ID: 0010_approvals
Revises: 0009_audit_blocks_immutable
Create Date: 2026-10-12 15:10:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0010_approvals"
down_revision: str | None = "0009_audit_blocks_immutable"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

P1_OUTCOMES = ("pending", "would_run", "would_request_approval", "no_automatic_action", "held")
OUTCOMES = (
    *P1_OUTCOMES,
    "awaiting_approval",
    "rejected",
    "expired",
    "refused",
    "precondition_failed",
    "running",
    "ran_verified",
    "ran_failed",
)
P1_CLOSE_REASONS = ("fault_cleared", "closed_by_user", "migrated")
CLOSE_REASONS = (*P1_CLOSE_REASONS, "approval_rejected", "action_verified")
P1_EVENT_TYPES = (
    "DETECTED",
    "DETECTION_GROUPED",
    "DECISION_RECORDED",
    "HELD",
    "RELEASED",
    "CLOSED",
    "RESOLUTION_RECORDED",
    "RESOLUTION_CATEGORISED",
)
EVENT_TYPES = (
    *P1_EVENT_TYPES,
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
)


def _in(column: str, values: Sequence[str]) -> str:
    return f"{column} IN ({', '.join(repr(value) for value in values)})"


def _replace_checks(
    outcomes: Sequence[str], close_reasons: Sequence[str], event_types: Sequence[str]
) -> None:
    op.drop_constraint("ck_incidents_outcome", "incidents", type_="check")
    op.create_check_constraint("ck_incidents_outcome", "incidents", _in("outcome", outcomes))
    op.drop_constraint("ck_incidents_close_reason", "incidents", type_="check")
    op.create_check_constraint(
        "ck_incidents_close_reason",
        "incidents",
        "close_reason IS NULL OR " + _in("close_reason", close_reasons),
    )
    op.drop_constraint("ck_incident_events_type", "incident_events", type_="check")
    op.create_check_constraint(
        "ck_incident_events_type", "incident_events", _in("type", event_types)
    )


def upgrade() -> None:
    op.drop_constraint("uq_action_decisions_incident_seq", "action_decisions", type_="unique")
    op.create_index(
        "uq_action_decisions_incident_proposal_seq",
        "action_decisions",
        ["incident_id", "decision_seq"],
        unique=True,
        postgresql_where=sa.text("phase = 'proposal'"),
    )
    _replace_checks(OUTCOMES, CLOSE_REASONS, EVENT_TYPES)

    op.create_table(
        "approvals",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "incident_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "incidents.id", name="fk_approvals_incident_id_incidents", ondelete="RESTRICT"
            ),
            nullable=False,
        ),
        sa.Column(
            "decision_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "action_decisions.id",
                name="fk_approvals_decision_id_action_decisions",
                ondelete="RESTRICT",
            ),
            nullable=False,
        ),
        sa.Column("product", sa.String(length=64), nullable=False),
        sa.Column("environment", sa.String(length=32), nullable=False),
        sa.Column("action_code", sa.String(length=16), nullable=False),
        sa.Column("entity", sa.String(length=128), nullable=False),
        sa.Column("parameters", postgresql.JSONB(), nullable=False),
        sa.Column("preview", postgresql.JSONB(), nullable=False),
        sa.Column("gate_check", sa.Integer(), nullable=False),
        sa.Column("gate_reason", sa.String(length=64), nullable=False),
        sa.Column("precondition_ok", sa.Boolean(), nullable=True),
        sa.Column("precondition_reason", sa.Text(), nullable=True),
        sa.Column("precondition_checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("requested_by", sa.String(length=128), nullable=False),
        sa.Column("raised_by", sa.String(length=128), nullable=True),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("decided_by", sa.String(length=128), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision_reason", sa.Text(), nullable=True),
        sa.Column("escalate_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("escalated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("workflow_id", sa.String(length=255), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "state IN ('pending', 'approved', 'rejected', 'expired', 'cancelled')",
            name="ck_approvals_state",
        ),
        sa.CheckConstraint(
            "state = 'pending' OR decided_at IS NOT NULL", name="ck_approvals_decided_at"
        ),
        sa.CheckConstraint(
            "state NOT IN ('approved', 'rejected') "
            "OR (decided_by IS NOT NULL AND length(trim(decision_reason)) >= 3)",
            name="ck_approvals_decision_reason",
        ),
    )
    op.create_index("ix_approvals_incident_id", "approvals", ["incident_id"])
    op.create_index("ix_approvals_state", "approvals", ["state"])
    op.create_index(
        "ix_approvals_pending",
        "approvals",
        ["requested_at"],
        postgresql_where=sa.text("state = 'pending'"),
    )


def downgrade() -> None:
    op.drop_index("ix_approvals_pending", table_name="approvals")
    op.drop_index("ix_approvals_state", table_name="approvals")
    op.drop_index("ix_approvals_incident_id", table_name="approvals")
    op.drop_table("approvals")

    # The values are bound, never written into the SQL (a CHECK constraint, above, can't take them).
    op.execute(
        sa.text("DELETE FROM incident_events WHERE NOT (type IN :types)").bindparams(
            sa.bindparam("types", list(P1_EVENT_TYPES), expanding=True)
        )
    )
    op.execute(
        sa.text(
            "UPDATE incidents SET outcome = 'would_request_approval' "
            "WHERE NOT (outcome IN :outcomes)"
        ).bindparams(sa.bindparam("outcomes", list(P1_OUTCOMES), expanding=True))
    )
    op.execute(
        sa.text(
            "UPDATE incidents SET close_reason = 'closed_by_user' WHERE close_reason IS NOT NULL "
            "AND NOT (close_reason IN :reasons)"
        ).bindparams(sa.bindparam("reasons", list(P1_CLOSE_REASONS), expanding=True))
    )
    _replace_checks(P1_OUTCOMES, P1_CLOSE_REASONS, P1_EVENT_TYPES)

    op.drop_index("uq_action_decisions_incident_proposal_seq", table_name="action_decisions")
    op.execute("DELETE FROM action_decisions WHERE phase = 'pre_execution'")
    op.create_unique_constraint(
        "uq_action_decisions_incident_seq", "action_decisions", ["incident_id", "decision_seq"]
    )
