"""0017_suspected_incidents

Phase 3, story 11 (decision G10): Suspected incidents.

- incidents gain the state SUSPECTED (opened with low confidence; nothing is proposed until a
  person confirms it) and the close reason `dismissed` (a person dismissed it as a false
  positive);
- timelines gain CONFIRMED.

Downgrade turns Suspected incidents back into open ones and dismissals into user closes, and
deletes CONFIRMED timeline entries.

Revision ID: 0017_suspected_incidents
Revises: 0016_detection_candidates
Create Date: 2026-10-15 16:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0017_suspected_incidents"
down_revision: str | None = "0016_detection_candidates"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STATES = (
    "OPEN",
    "LOGGED_ONLY",
    "HELD",
    "AWAITING_APPROVAL",
    "EXECUTING",
    "HEALING",
    "AWAITING_DBA",
    "RESYNC_WINDOW",
    "INVESTIGATING",
    "FAILED",
    "AWAITING_CODE_FIX",
    "RESOLVED",
    "CLOSED",
)
CLOSE_REASONS = (
    "fault_cleared",
    "closed_by_user",
    "migrated",
    "approval_rejected",
    "action_verified",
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
)


def _in(column: str, values: Sequence[str]) -> str:
    return f"{column} IN ({', '.join(repr(value) for value in values)})"


def _replace_checks(
    states: Sequence[str], close_reasons: Sequence[str], event_types: Sequence[str]
) -> None:
    op.drop_constraint("ck_incidents_status", "incidents", type_="check")
    op.create_check_constraint("ck_incidents_status", "incidents", _in("status", states))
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
    _replace_checks(
        (*STATES, "SUSPECTED"), (*CLOSE_REASONS, "dismissed"), (*EVENT_TYPES, "CONFIRMED")
    )


def downgrade() -> None:
    op.execute("DELETE FROM incident_events WHERE type = 'CONFIRMED'")
    op.execute("UPDATE incidents SET status = 'OPEN' WHERE status = 'SUSPECTED'")
    op.execute(
        "UPDATE incidents SET close_reason = 'closed_by_user' WHERE close_reason = 'dismissed'"
    )
    _replace_checks(STATES, CLOSE_REASONS, EVENT_TYPES)
