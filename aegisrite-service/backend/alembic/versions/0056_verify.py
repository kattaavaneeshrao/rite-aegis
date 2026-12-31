"""0056_verify

Aegis v2, package B6 (Verify): after the product reports an action worked, the incident goes to
VERIFYING and Verify re-checks it over a quiet window before it is resolved.

- `incidents.status` accepts `VERIFYING`.
- timeline entries VERIFY_STARTED, VERIFY_PASSED, VERIFY_FAILED, VERIFY_RETRY, VERIFY_GAVE_UP,
  FIX_RECORD_DRAFTED, FIX_RECORD_APPROVED and FIX_RECORD_REJECTED.
- `incident_verifications`: one row per re-check (attempt number, the window, each check and its
  result, what happens next).
- `fix_records`: the record Verify's model drafts for a verified incident, for a person to approve
  into the knowledge base or reject; `kb_pushed` and its retry bookkeeping.
- the `verify` agent (registered as planned in 0051) is deployed and re-carded.

Downgrade: an incident being verified goes back to OPEN, the new timeline entries and delivery
records are removed, the checks are restored to 0055's, both tables are dropped and the Verify
agent is planned again. Chained after 0055 (Planning) so the migration history has one head.

Revision ID: 0056_verify
Revises: 0055_planning_rounds
Create Date: 2026-10-30 10:00:00.000000

"""

import json
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0056_verify"
down_revision: str | None = "0055_planning_rounds"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STATES = (
    "OPEN",
    "SUSPECTED",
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
)
NEW_EVENT_TYPES = (
    "VERIFY_STARTED",
    "VERIFY_PASSED",
    "VERIFY_FAILED",
    "VERIFY_RETRY",
    "VERIFY_GAVE_UP",
    "FIX_RECORD_DRAFTED",
    "FIX_RECORD_APPROVED",
    "FIX_RECORD_REJECTED",
)
NEW_NOTIFICATION_KINDS = ("verify_failed", "fix_record_pending")

VERIFY_CARD = (
    "After the product says a fix worked, re-checks over a quiet window (code, no model): the "
    "rule has not fired again, the box's probe answers, a database's figures are back to normal. "
    "Passed: the incident is resolved and its model drafts a fix record for a person to approve "
    "into the knowledge base. Failed once: back to the Diagnose agent with the failed attempt; "
    "failed twice: people.",
    "The product reporting an action succeeded",
    [
        "The incident's detections, the System Map's probes and database samples (read-only)",
        "The LLM gateway",
    ],
    [
        "Read-only: runs nothing",
        "A second failure waits for people",
        "A fix record reaches the knowledge base only when a person approves it",
        "Structured output",
        "Redaction",
    ],
)
# The card 0051 gave it, for the downgrade.
PLANNED_CARD = (
    "Planned, not built yet. After a fix has run it will read the same evidence again and say, "
    "with its model, whether the fault is gone. A first failure goes back to the Diagnose "
    "agent; a second waits for people.",
    "A fix finishing (from the Aegis v2 build)",
    ["Read-only signal and log reads", "The LLM gateway"],
    [
        "Read-only: runs nothing",
        "Structured output",
        "Redaction",
        "A second failure waits for people",
    ],
)


def _card(statement: sa.TextClause, card: tuple[str, str, list[str], list[str]]) -> None:
    """The Verify agent's card: the SQL is fixed, the card's text is bound."""
    description, triggered_by, tools, guardrails = card
    op.execute(
        statement.bindparams(
            description=description,
            triggered_by=triggered_by,
            tools=json.dumps(tools),
            guardrails=json.dumps(guardrails),
        )
    )


def _in(column: str, values: Sequence[str]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _checks(states: Sequence[str], event_types: Sequence[str]) -> None:
    op.drop_constraint("ck_incidents_status", "incidents", type_="check")
    op.create_check_constraint("ck_incidents_status", "incidents", _in("status", states))
    op.drop_constraint("ck_incident_events_type", "incident_events", type_="check")
    op.create_check_constraint(
        "ck_incident_events_type", "incident_events", _in("type", event_types)
    )


def _timestamps() -> list[sa.Column[object]]:
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    ]


def upgrade() -> None:
    _checks((*STATES[:-2], "VERIFYING", *STATES[-2:]), (*EVENT_TYPES, *NEW_EVENT_TYPES))

    op.create_table(
        "incident_verifications",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "incident_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("incidents.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "action_run_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("action_runs.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("window_seconds", sa.Integer(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("start_seq", sa.Integer(), nullable=False),
        sa.Column(
            "checks",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("next", sa.String(24), nullable=True),
        *_timestamps(),
        sa.UniqueConstraint("incident_id", "attempt", name="uq_incident_verifications_attempt"),
        sa.CheckConstraint(
            _in("state", ("checking", "verified", "failed", "cancelled")),
            name="ck_incident_verifications_state",
        ),
        sa.CheckConstraint(
            "next IS NULL OR " + _in("next", ("resolved", "retry_diagnose", "waiting_for_people")),
            name="ck_incident_verifications_next",
        ),
        sa.CheckConstraint("window_seconds > 0", name="ck_incident_verifications_window"),
    )
    op.create_index("ix_incident_verifications_incident", "incident_verifications", ["incident_id"])

    op.create_table(
        "fix_records",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "incident_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("incidents.id", ondelete="RESTRICT"),
            nullable=False,
            unique=True,
        ),
        sa.Column(
            "verification_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("incident_verifications.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("incident_ref", sa.String(64), nullable=False),
        sa.Column("product", sa.String(64), nullable=False),
        sa.Column("environment", sa.String(32), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("root_cause", sa.Text(), nullable=False),
        sa.Column("resolution", sa.Text(), nullable=False),
        sa.Column("resolution_type", sa.String(16), nullable=False),
        sa.Column("verification_outcome", sa.String(16), nullable=False),
        sa.Column(
            "actions", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
        sa.Column("evidence_summary", sa.Text(), nullable=False, server_default=""),
        sa.Column("drafted_by", sa.String(16), nullable=False),
        sa.Column("drafted_note", sa.String(300), nullable=True),
        sa.Column("drafted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("decided_by", sa.String(128), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision_reason", sa.String(500), nullable=True),
        sa.Column("kb_pushed", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("kb_pushed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("kb_attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("kb_error", sa.String(300), nullable=True),
        *_timestamps(),
        sa.CheckConstraint(
            _in("status", ("pending", "approved", "rejected")), name="ck_fix_records_status"
        ),
        sa.CheckConstraint(
            _in("drafted_by", ("verify", "fallback")), name="ck_fix_records_drafted_by"
        ),
        sa.CheckConstraint(
            _in("resolution_type", ("action", "manual")), name="ck_fix_records_resolution_type"
        ),
        sa.CheckConstraint(
            _in("verification_outcome", ("verified",)), name="ck_fix_records_outcome"
        ),
        sa.CheckConstraint(
            "status = 'pending' OR (decided_by IS NOT NULL AND decided_at IS NOT NULL)",
            name="ck_fix_records_decided",
        ),
    )
    op.create_index("ix_fix_records_status", "fix_records", ["status", "drafted_at"])
    op.create_index("ix_fix_records_product", "fix_records", ["product", "environment"])

    _card(
        sa.text(
            "UPDATE agents SET deployed = true, description = :description, "
            "triggered_by = :triggered_by, tools = CAST(:tools AS jsonb), "
            "guardrails = CAST(:guardrails AS jsonb) WHERE key = 'verify'"
        ),
        VERIFY_CARD,
    )


def downgrade() -> None:
    _card(
        sa.text(
            "UPDATE agents SET deployed = false, description = :description, "
            "triggered_by = :triggered_by, tools = CAST(:tools AS jsonb), "
            "guardrails = CAST(:guardrails AS jsonb), last_heartbeat_at = NULL WHERE key = 'verify'"
        ),
        PLANNED_CARD,
    )
    op.drop_index("ix_fix_records_product", table_name="fix_records")
    op.drop_index("ix_fix_records_status", table_name="fix_records")
    op.drop_table("fix_records")
    op.drop_index("ix_incident_verifications_incident", table_name="incident_verifications")
    op.drop_table("incident_verifications")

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
    op.execute("UPDATE incidents SET status = 'OPEN' WHERE status = 'VERIFYING'")
    _checks(STATES, EVENT_TYPES)
