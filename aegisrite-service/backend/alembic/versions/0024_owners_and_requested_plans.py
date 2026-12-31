"""0024_owners_and_requested_plans

Phase 3, the two gaps story 23 left (15 Oct 2026):

- `incidents.owner` and `incidents.owner_contact`: who an incident no known fault explains
  was routed to, from the product's owners list (`backend/packs/<product>/owners.yaml`);
- `action_decisions.requested_by` and `action_decisions.solution_version`: a proposal a person
  asked for from a solution's recommended plan. It is decided at tier `approve` and that person
  can't approve it (G30);
- timeline entries INCIDENT_ROUTED and PLAN_REQUESTED.

Revision ID: 0024_owners_and_requested_plans
Revises: 0023_solution_investigation
Create Date: 2026-10-15 22:30:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0024_owners_and_requested_plans"
down_revision: str | None = "0023_solution_investigation"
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
)
NEW_EVENT_TYPES = ("INCIDENT_ROUTED", "PLAN_REQUESTED")


def _event_types(types: Sequence[str]) -> None:
    op.drop_constraint("ck_incident_events_type", "incident_events", type_="check")
    op.create_check_constraint(
        "ck_incident_events_type",
        "incident_events",
        f"type IN ({', '.join(repr(t) for t in types)})",
    )


def upgrade() -> None:
    op.add_column("incidents", sa.Column("owner", sa.String(128), nullable=True))
    op.add_column("incidents", sa.Column("owner_contact", sa.String(255), nullable=True))
    op.add_column("action_decisions", sa.Column("requested_by", sa.String(128), nullable=True))
    op.add_column("action_decisions", sa.Column("solution_version", sa.Integer(), nullable=True))
    _event_types((*EVENT_TYPES, *NEW_EVENT_TYPES))


def downgrade() -> None:
    op.execute("DELETE FROM incident_events WHERE type IN ('INCIDENT_ROUTED', 'PLAN_REQUESTED')")
    _event_types(EVENT_TYPES)
    op.drop_column("action_decisions", "solution_version")
    op.drop_column("action_decisions", "requested_by")
    op.drop_column("incidents", "owner_contact")
    op.drop_column("incidents", "owner")
