"""0059_sdlc_integration

Aegis v2, Phase 6 (the SDLC Service integration, backend): an incident waiting for a code fix
(`AWAITING_CODE_FIX`) can be approved by a person, sent to the SDLC Service as a signed work item,
and followed through the service's signed events to a merged pull request.

- `sdlc_work_items`: one approved code fix (the code-fix approval id, the service's work item id,
  the idempotency key, status, round 1 to 3, "not reproduced", the pull request URL, the last event
  applied, send retries). At most one work item per incident is active (a partial unique index).
- `sdlc_events`: every event the service delivered, once, and what was done with it.
- `incident_verifications.work_item_id`: a verification that starts from a merged code fix has no
  action run.
- timeline entries CODE_FIX_APPROVED ... CODE_FIX_FAILED (17), the close reason
  `code_fix_verified` and the fix-record resolution type `code_fix` (the knowledge base already
  takes it). The `notification_deliveries.kind` column has no check, so the three new kinds
  (`code_fix_question`, `code_fix_review`, `code_fix_failed`) need no constraint.

Downgrade: the new timeline entries and delivery records are removed, an incident closed by a
verified code fix reads `action_verified` again, fix records of type `code_fix` and verifications
that started from a code fix are deleted (they have no action run to stand on), the checks are
restored to 0057's and both tables are dropped. The audit ledger's CODE_FIX_* blocks stay: the
ledger is immutable. Chained after 0058 (the SDLC agents) so the history has one head.

Revision ID: 0059_sdlc_integration
Revises: 0058_sdlc_agents
Create Date: 2026-11-03 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0059_sdlc_integration"
down_revision: str | None = "0058_sdlc_agents"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CLOSE_REASONS = (
    "fault_cleared",
    "closed_by_user",
    "migrated",
    "approval_rejected",
    "action_verified",
    "dismissed",
    "manual_fix",
)
NEW_CLOSE_REASONS = ("code_fix_verified",)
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
    "DIAGNOSE_STARTED",
    "DIAGNOSE_COMPLETED",
    "DIAGNOSE_TIMED_OUT",
    "PLAN_PROPOSED",
    "CODE_CHANGE_NEEDED",
    "NO_PLAN",
    "REPLAN_REQUESTED",
    "PLANNING_ROUNDS_EXHAUSTED",
    "VERIFY_STARTED",
    "VERIFY_PASSED",
    "VERIFY_FAILED",
    "VERIFY_RETRY",
    "VERIFY_GAVE_UP",
    "FIX_RECORD_DRAFTED",
    "FIX_RECORD_APPROVED",
    "FIX_RECORD_REJECTED",
)
NEW_EVENT_TYPES = (
    "CODE_FIX_APPROVED",
    "CODE_FIX_REJECTED",
    "CODE_FIX_SUBMITTED",
    "CODE_FIX_SUBMIT_FAILED",
    "CODE_FIX_ACCEPTED",
    "CODE_FIX_REFUSED",
    "CODE_FIX_QUESTION",
    "CODE_FIX_ANSWERED",
    "CODE_FIX_NOT_REPRODUCED",
    "CODE_FIX_PR_OPENED",
    "CODE_FIX_READY",
    "CODE_FIX_REWORK",
    "CODE_FIX_CHANGES_REQUESTED",
    "CODE_FIX_CANCEL_REQUESTED",
    "CODE_FIX_MERGED",
    "CODE_FIX_CLOSED",
    "CODE_FIX_FAILED",
)
NEW_NOTIFICATION_KINDS = ("code_fix_question", "code_fix_review", "code_fix_failed")
RESOLUTION_TYPES = ("action", "manual")
NEW_RESOLUTION_TYPES = ("code_fix",)

ACTIVE_STATUSES = (
    "SUBMITTING",
    "RECEIVED",
    "ACCEPTED",
    "NEEDS_INFO",
    "CODING",
    "PR_OPEN",
    "DONE",
)
TERMINAL_STATUSES = ("SUBMIT_FAILED", "REJECTED", "MERGED", "CLOSED", "FAILED", "CANCELLED")


def _in(column: str, values: Sequence[str]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _checks(
    close_reasons: Sequence[str], event_types: Sequence[str], resolution_types: Sequence[str]
) -> None:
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
    op.drop_constraint("ck_fix_records_resolution_type", "fix_records", type_="check")
    op.create_check_constraint(
        "ck_fix_records_resolution_type", "fix_records", _in("resolution_type", resolution_types)
    )


def upgrade() -> None:
    _checks(
        (*CLOSE_REASONS, *NEW_CLOSE_REASONS),
        (*EVENT_TYPES, *NEW_EVENT_TYPES),
        (*RESOLUTION_TYPES, *NEW_RESOLUTION_TYPES),
    )
    op.add_column("incident_verifications", sa.Column("work_item_id", sa.String(64), nullable=True))

    op.create_table(
        "sdlc_work_items",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "incident_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("incidents.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("approval_id", postgresql.UUID(as_uuid=True), nullable=False, unique=True),
        sa.Column("work_item_id", sa.String(64), nullable=True, unique=True),
        sa.Column("idempotency_key", sa.String(128), nullable=False, unique=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("round", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("not_reproduced", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("not_reproduced_reason", sa.Text(), nullable=True),
        sa.Column("mr_url", sa.Text(), nullable=True),
        sa.Column("last_event_id", sa.String(26), nullable=True),
        sa.Column("last_event_seq", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("approver", sa.String(128), nullable=False),
        sa.Column("requester", sa.String(128), nullable=False),
        sa.Column("approval_reason", sa.String(500), nullable=False),
        sa.Column("repository", sa.String(140), nullable=False),
        sa.Column("base_branch", sa.String(255), nullable=False),
        sa.Column("request", postgresql.JSONB(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.String(300), nullable=True),
        sa.Column("end_reason", sa.String(48), nullable=True),
        sa.Column("end_detail", sa.Text(), nullable=True),
        sa.Column("open_question", postgresql.JSONB(), nullable=True),
        sa.Column("summary", postgresql.JSONB(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            _in("status", (*ACTIVE_STATUSES, *TERMINAL_STATUSES)),
            name="ck_sdlc_work_items_status",
        ),
        sa.CheckConstraint("round >= 1 AND round <= 3", name="ck_sdlc_work_items_round"),
        sa.CheckConstraint("attempts >= 0", name="ck_sdlc_work_items_attempts"),
    )
    op.create_index(
        "uq_sdlc_work_items_active_incident",
        "sdlc_work_items",
        ["incident_id"],
        unique=True,
        postgresql_where=sa.text(_in("status", ACTIVE_STATUSES)),
    )
    op.create_index("ix_sdlc_work_items_incident", "sdlc_work_items", ["incident_id", "created_at"])
    op.create_index(
        "ix_sdlc_work_items_due",
        "sdlc_work_items",
        ["next_attempt_at"],
        postgresql_where=sa.text("status = 'SUBMITTING'"),
    )

    op.create_table(
        "sdlc_events",
        sa.Column("event_id", sa.String(26), primary_key=True),
        sa.Column(
            "sdlc_work_item_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("sdlc_work_items.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("type", sa.String(24), nullable=False),
        sa.Column("round", sa.Integer(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("outcome", sa.String(8), nullable=False),
        sa.Column("outcome_detail", sa.String(200), nullable=True),
        sa.Column("signal_state", sa.String(8), nullable=False, server_default="none"),
        sa.CheckConstraint(
            _in("outcome", ("applied", "stale", "ignored")), name="ck_sdlc_events_outcome"
        ),
        sa.CheckConstraint(
            _in("signal_state", ("none", "pending", "sent")), name="ck_sdlc_events_signal_state"
        ),
    )
    op.create_index("ix_sdlc_events_item", "sdlc_events", ["sdlc_work_item_id", "event_id"])
    op.create_index(
        "ix_sdlc_events_signal",
        "sdlc_events",
        ["signal_state"],
        postgresql_where=sa.text("signal_state = 'pending'"),
    )


def downgrade() -> None:
    op.drop_index("ix_sdlc_events_signal", table_name="sdlc_events")
    op.drop_index("ix_sdlc_events_item", table_name="sdlc_events")
    op.drop_table("sdlc_events")
    op.drop_index("ix_sdlc_work_items_due", table_name="sdlc_work_items")
    op.drop_index("ix_sdlc_work_items_incident", table_name="sdlc_work_items")
    op.drop_index("uq_sdlc_work_items_active_incident", table_name="sdlc_work_items")
    op.drop_table("sdlc_work_items")

    # A verification that started from a merged code fix has no action run: it goes, and a fix
    # record of type code_fix with it (its verification link is set null, so remove it first).
    op.execute("DELETE FROM fix_records WHERE resolution_type = 'code_fix'")
    op.execute("DELETE FROM incident_verifications WHERE work_item_id IS NOT NULL")
    op.drop_column("incident_verifications", "work_item_id")

    op.execute(
        sa.text("DELETE FROM notification_deliveries WHERE kind IN :kinds").bindparams(
            sa.bindparam("kinds", list(NEW_NOTIFICATION_KINDS), expanding=True)
        )
    )
    op.execute(
        sa.text("DELETE FROM incident_events WHERE type IN :types").bindparams(
            sa.bindparam("types", list(NEW_EVENT_TYPES), expanding=True)
        )
    )
    op.execute(
        "UPDATE incidents SET close_reason = 'action_verified' "
        "WHERE close_reason = 'code_fix_verified'"
    )
    _checks(CLOSE_REASONS, EVENT_TYPES, RESOLUTION_TYPES)
