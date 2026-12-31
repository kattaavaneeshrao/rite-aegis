"""0027_manual_fix

Phase 3, story 29 (decision G31): "Do it myself".

- outcome `in_hand`: a person took the incident on to do by hand; any pending approval was
  cancelled so nothing runs meanwhile;
- close reason `manual_fix`: they pressed Done with a note; the resolution record is `manual`,
  categorised as fixed manually, so it is eligible as fix knowledge (decision D5);
- timeline entry MANUAL_TAKEN.

Revision ID: 0027_manual_fix
Revises: 0026_solution_chat
Create Date: 2026-10-16 01:30:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0027_manual_fix"
down_revision: str | None = "0026_solution_chat"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OUTCOMES = (
    "pending",
    "would_run",
    "would_request_approval",
    "no_automatic_action",
    "held",
    "awaiting_approval",
    "rejected",
    "expired",
    "refused",
    "precondition_failed",
    "running",
    "ran_verified",
    "ran_failed",
)
CLOSE_REASONS = (
    "fault_cleared",
    "closed_by_user",
    "migrated",
    "approval_rejected",
    "action_verified",
    "dismissed",
)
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
)


def _in(column: str, values: Sequence[str]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _checks(outcomes: Sequence[str], reasons: Sequence[str], events: Sequence[str]) -> None:
    op.drop_constraint("ck_incidents_outcome", "incidents", type_="check")
    op.create_check_constraint("ck_incidents_outcome", "incidents", _in("outcome", outcomes))
    op.drop_constraint("ck_incidents_close_reason", "incidents", type_="check")
    op.create_check_constraint(
        "ck_incidents_close_reason",
        "incidents",
        "close_reason IS NULL OR " + _in("close_reason", reasons),
    )
    op.drop_constraint("ck_incident_events_type", "incident_events", type_="check")
    op.create_check_constraint("ck_incident_events_type", "incident_events", _in("type", events))


def upgrade() -> None:
    _checks((*OUTCOMES, "in_hand"), (*CLOSE_REASONS, "manual_fix"), (*EVENT_TYPES, "MANUAL_TAKEN"))


def downgrade() -> None:
    op.execute("DELETE FROM incident_events WHERE type = 'MANUAL_TAKEN'")
    op.execute("UPDATE incidents SET outcome = 'pending' WHERE outcome = 'in_hand'")
    op.execute(
        "UPDATE incidents SET close_reason = 'closed_by_user' WHERE close_reason = 'manual_fix'"
    )
    _checks(OUTCOMES, CLOSE_REASONS, EVENT_TYPES)
