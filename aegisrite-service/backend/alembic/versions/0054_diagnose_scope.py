"""0054_diagnose_scope

Aegis v2, package B3 (Diagnose):

- `incident_solutions.scope` (jsonb): what the incident touches, worked out by code: affected
  boxes, related open incidents, a suggested merge. Null for drafts from before B3.
- `incident_solutions.diagnose_timed_out` (bool, default false): Planning went ahead before the
  diagnosis was ready.
- `db_activity`: the latest sessions and slowest queries of each database box, collected by the
  signals service with the box's read-only user; one row per box.
- timeline events DIAGNOSE_STARTED, DIAGNOSE_COMPLETED, DIAGNOSE_TIMED_OUT.

Downgrade deletes those three events (the timeline's check no longer allows them), drops the
table and the two columns.

Revision ID: 0054_diagnose_scope
Revises: 0053_agent_step_rationale
Create Date: 2026-10-29 19:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0054_diagnose_scope"
down_revision: str | None = "0053_agent_step_rationale"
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
    "SOLUTION_PROPOSED",
    "SOLUTION_REJECTED",
    "INCIDENT_ROUTED",
    "PLAN_REQUESTED",
    "MANUAL_TAKEN",
)
NEW_EVENT_TYPES = ("DIAGNOSE_STARTED", "DIAGNOSE_COMPLETED", "DIAGNOSE_TIMED_OUT")


def _in(column: str, values: Sequence[str]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _event_check(events: Sequence[str]) -> None:
    op.drop_constraint("ck_incident_events_type", "incident_events", type_="check")
    op.create_check_constraint("ck_incident_events_type", "incident_events", _in("type", events))


def upgrade() -> None:
    _event_check((*EVENT_TYPES, *NEW_EVENT_TYPES))
    op.add_column(
        "incident_solutions",
        sa.Column("scope", postgresql.JSONB(none_as_null=True), nullable=True),
    )
    op.add_column(
        "incident_solutions",
        sa.Column(
            "diagnose_timed_out", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
    )
    op.create_table(
        "db_activity",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("product", sa.String(length=32), nullable=False),
        sa.Column("environment", sa.String(length=32), nullable=False),
        sa.Column("component_id", sa.String(length=40), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sessions", postgresql.JSONB(), nullable=False),
        sa.Column("slow_queries", postgresql.JSONB(), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
    )
    op.create_index(
        "uq_db_activity_key",
        "db_activity",
        ["product", "environment", "component_id"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("uq_db_activity_key", table_name="db_activity")
    op.drop_table("db_activity")
    op.drop_column("incident_solutions", "diagnose_timed_out")
    op.drop_column("incident_solutions", "scope")
    op.execute(
        sa.text("DELETE FROM incident_events WHERE type IN :types").bindparams(
            sa.bindparam("types", list(NEW_EVENT_TYPES), expanding=True)
        )
    )
    _event_check(EVENT_TYPES)
