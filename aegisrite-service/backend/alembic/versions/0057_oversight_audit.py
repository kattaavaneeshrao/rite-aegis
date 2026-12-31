"""0057_oversight_audit

Aegis v2, package B7: Oversight watches every decision, and Audit reviews on intervals.

- `oversight_reviews`: a model's review of one decision (verdict ok, concern or serious, a reason,
  what was checked) and what a person said about it; `oversight_queue`: the decisions waiting
  for a review (the backlog); `oversight_cursors`: how far each decision table has been read.
  The cursors start now, so only decisions made from this migration on are reviewed.
- `audit_reports`, `audit_findings`, `audit_report_items`: the Audit agent's interval reviews.
- `notification_deliveries.incident_id` may be null: a serious review of a decision that has no
  incident (a dismissal) is still told to the boxes, as kind `oversight_serious`.
- The Oversight agent goes live (deployed, new card) and the Audit agent's card says its periodic
  review runs.

Chained after 0056 (Verify, B6). Neither migration's CHECK constraints overlap: this one adds only
new tables (with their own checks) and loosens a column's null rule, so 0056's widened lists on
`incidents.status` and `incident_events.type` are untouched here and stay in force on downgrade.

Downgrade drops the three groups of tables, the `oversight_serious` deliveries and the findings
Oversight opened (their ledger blocks stay: the ledger is immutable), deletes the runs these
agents wrote for this package, makes `incident_id` required again (deliveries without one are
deleted first) and puts the 0052 cards back (Oversight planned, not deployed).

Revision ID: 0057_oversight_audit
Revises: 0056_verify
Create Date: 2026-10-30 10:00:00.000000

"""

import json
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0057_oversight_audit"
down_revision: str | None = "0056_verify"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

VERDICTS = ("ok", "concern", "serious")
REVIEW_AGENTS = ("detect", "diagnose", "planning", "verify", "gate", "person")
DECISION_KINDS = (
    "detection",
    "diagnosis",
    "plan",
    "gate",
    "approval",
    "rejection",
    "verify",
    "other",
)
HUMAN_VERDICTS = ("agreed", "disagreed")
REPORT_STATUSES = ("complete", "partial")
REPORT_TRIGGERS = ("schedule", "manual")
FINDING_SEVERITIES = ("info", "concern", "serious")
ITEM_KINDS = ("incident", "dismissal", "oversight_review")
# The decision tables Oversight reads (app.oversight.sources), each from this migration on.
SOURCES = (
    "detection_decisions",
    "incident_solutions",
    "action_decisions",
    "approvals",
    "solution_feedback",
    "incident_events",
    "incident_verifications",
    "fix_records",
)

OVERSIGHT = (
    "Watches every decision as it happens. Every minute it reads the decisions recorded since its "
    "last look (what Detect decided, Diagnose's causes, Planning's plans, the decision gate's "
    "answers, Verify's results, and what people approved, rejected or took over) and a model "
    "reviews each one with its evidence and the incident's facts: ok, concern or serious. It "
    "runs beside the incidents, never in their path. A serious review opens a finding on the "
    "Security page and a notification; people mark each review agreed or disagreed. At most a "
    "set number of reviews an hour: the rest wait their turn, oldest first.",
    "Its schedule, every minute: the decisions recorded since its last look",
    [
        "The decision log (read-only)",
        "The incident facts (read-only)",
        "The LLM gateway",
        "Security findings",
        "Notifications",
    ],
    [
        "Never in an incident's critical path",
        "Reviews and flags only: changes and runs nothing",
        "A set number of reviews an hour; the rest wait, oldest first",
        "Paused with its switch: nothing is reviewed and the backlog is kept",
        "Structured output",
        "Redaction",
    ],
)
AUDIT = (
    "Reviews on set intervals: every hour it checks the hash chain of the audit ledger, and every "
    "week (and when an Admin asks) one model-backed review of a sample of closed incidents: were "
    "the plans sound, did the fit score match the outcome, did Verify agree, what did Detect "
    "dismiss, and did Oversight flag the right things. The review is a report with findings. A "
    "broken chain opens a critical finding on the Security page and an incident in every "
    "environment.",
    "Its schedules: the hash-chain check every hour; the interval review of closed incidents "
    "(weekly by default) and on request",
    [
        "The audit ledger (read-only)",
        "Closed incidents and the decision log (read-only)",
        "Security findings",
        "The incident intake",
        "The LLM gateway (for the interval review)",
    ],
    [
        "Never changes the ledger",
        "Same intake as every detection",
        "Reviews and reports only: runs nothing",
        "Structured output",
        "Redaction",
    ],
)

# The 0052 cards, for the downgrade.
OLD_OVERSIGHT = (
    "Watches every decision as it happens (built in a later Aegis v2 package, B7): a model "
    "reviews each decision with its context and says whether it looks right, never in the "
    "incident's path. Planned, not deployed until then.",
    "Every decision, as it is recorded (from B7)",
    ["The decision log (read-only)", "The LLM gateway"],
    [
        "Never in an incident's critical path",
        "Reviews and flags only: changes and runs nothing",
        "Structured output",
        "Redaction",
    ],
)
OLD_AUDIT = (
    "Reviews on set intervals: every hour it checks the hash chain of the audit ledger, and "
    "periodically it reviews a sample of decisions (the periodic review is built later, in "
    "Aegis v2 package B7). A broken chain opens a critical finding on the Security page and an "
    "incident in every environment.",
    "Its schedules: the hash-chain check every hour; the periodic review of decisions (from B7)",
    [
        "The audit ledger (read-only)",
        "Security findings",
        "The incident intake",
        "The LLM gateway (for the periodic review, from B7)",
    ],
    [
        "Never changes the ledger",
        "Same intake as every detection",
        "Reviews and reports only: runs nothing",
        "Redaction",
    ],
)


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


# An agent's card, with its deployed flag set (true or false) or left as it is (None). The SQL is
# fixed; the card's text is bound.
CARD_SQL = {
    None: sa.text(
        "UPDATE agents SET description = :description, triggered_by = :triggered_by, "
        "tools = CAST(:tools AS jsonb), guardrails = CAST(:guardrails AS jsonb) WHERE key = :key"
    ),
    True: sa.text(
        "UPDATE agents SET deployed = true, description = :description, "
        "triggered_by = :triggered_by, tools = CAST(:tools AS jsonb), "
        "guardrails = CAST(:guardrails AS jsonb) WHERE key = :key"
    ),
    False: sa.text(
        "UPDATE agents SET deployed = false, description = :description, "
        "triggered_by = :triggered_by, tools = CAST(:tools AS jsonb), "
        "guardrails = CAST(:guardrails AS jsonb) WHERE key = :key"
    ),
}


def _card(key: str, card: tuple[str, str, list[str], list[str]], *, deployed: bool | None) -> None:
    description, triggered_by, tools, guardrails = card
    op.execute(
        CARD_SQL[deployed].bindparams(
            description=description,
            triggered_by=triggered_by,
            tools=json.dumps(tools),
            guardrails=json.dumps(guardrails),
            key=key,
        )
    )


def upgrade() -> None:
    op.create_table(
        "oversight_reviews",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("product", sa.String(64), nullable=False),
        sa.Column("environment", sa.String(32), nullable=False),
        sa.Column(
            "incident_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("incidents.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("incident_ref", sa.String(64), nullable=True),
        sa.Column("agent", sa.String(16), nullable=False),
        sa.Column("decision_kind", sa.String(16), nullable=False),
        sa.Column("decision_table", sa.String(32), nullable=False),
        sa.Column("decision_id", sa.String(64), nullable=False),
        sa.Column("audit_block_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("decision_summary", sa.Text(), nullable=False),
        sa.Column("verdict", sa.String(8), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("checks", postgresql.JSONB(), nullable=False),
        sa.Column("model", sa.String(128), nullable=True),
        sa.Column("human_verdict", sa.String(10), nullable=True),
        sa.Column("human_by", sa.String(128), nullable=True),
        sa.Column("human_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("human_note", sa.Text(), nullable=True),
        sa.UniqueConstraint("decision_table", "decision_id", name="uq_oversight_reviews_decision"),
        sa.CheckConstraint(_in("verdict", VERDICTS), name="ck_oversight_reviews_verdict"),
        sa.CheckConstraint(_in("agent", REVIEW_AGENTS), name="ck_oversight_reviews_agent"),
        sa.CheckConstraint(_in("decision_kind", DECISION_KINDS), name="ck_oversight_reviews_kind"),
        sa.CheckConstraint(
            f"human_verdict IS NULL OR {_in('human_verdict', HUMAN_VERDICTS)}",
            name="ck_oversight_reviews_human",
        ),
    )
    op.create_index("ix_oversight_reviews_reviewed", "oversight_reviews", ["reviewed_at"])
    op.create_index(
        "ix_oversight_reviews_scope", "oversight_reviews", ["product", "verdict", "reviewed_at"]
    )
    op.create_index("ix_oversight_reviews_incident", "oversight_reviews", ["incident_id"])

    op.create_table(
        "oversight_queue",
        sa.Column("decision_table", sa.String(32), primary_key=True),
        sa.Column("decision_id", sa.String(64), primary_key=True),
        sa.Column("product", sa.String(64), nullable=False),
        sa.Column("environment", sa.String(32), nullable=False),
        sa.Column("incident_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("agent", sa.String(16), nullable=False),
        sa.Column("decision_kind", sa.String(16), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("enqueued_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("detail", postgresql.JSONB(), nullable=False),
    )
    op.create_index("ix_oversight_queue_decided", "oversight_queue", ["decided_at"])

    op.create_table(
        "oversight_cursors",
        sa.Column("source", sa.String(32), primary_key=True),
        sa.Column("cursor_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("cursor_id", sa.String(64), nullable=False),
    )
    for source in SOURCES:
        op.execute(
            sa.text(
                "INSERT INTO oversight_cursors (source, cursor_at, cursor_id) "
                "VALUES (:source, now(), '')"
            ).bindparams(source=source)
        )

    op.create_table(
        "audit_reports",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("period_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("period_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sample_size", sa.Integer(), nullable=False),
        sa.Column("findings_count", sa.Integer(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("status", sa.String(10), nullable=False),
        sa.Column("trigger", sa.String(10), nullable=False),
        sa.Column("requested_by", sa.String(128), nullable=True),
        sa.Column("model", sa.String(128), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("stats", postgresql.JSONB(), nullable=False),
        sa.CheckConstraint(_in("status", REPORT_STATUSES), name="ck_audit_reports_status"),
        sa.CheckConstraint(_in("trigger", REPORT_TRIGGERS), name="ck_audit_reports_trigger"),
    )
    op.create_index("ix_audit_reports_created", "audit_reports", ["created_at"])
    op.create_table(
        "audit_findings",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "report_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("audit_reports.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("severity", sa.String(8), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("detail", sa.Text(), nullable=False),
        sa.Column("incident_ids", postgresql.JSONB(), nullable=False),
        sa.Column("audit_block_ids", postgresql.JSONB(), nullable=False),
        sa.UniqueConstraint("report_id", "seq", name="uq_audit_findings_seq"),
        sa.CheckConstraint(_in("severity", FINDING_SEVERITIES), name="ck_audit_findings_severity"),
    )
    op.create_table(
        "audit_report_items",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "report_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("audit_reports.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("incident_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("ref", sa.String(64), nullable=True),
        sa.Column("outcome", sa.String(64), nullable=False),
        sa.Column("note", sa.Text(), nullable=False),
        sa.UniqueConstraint("report_id", "seq", name="uq_audit_report_items_seq"),
        sa.CheckConstraint(_in("kind", ITEM_KINDS), name="ck_audit_report_items_kind"),
    )

    op.alter_column("notification_deliveries", "incident_id", nullable=True)

    _card("oversight", OVERSIGHT, deployed=True)
    _card("audit", AUDIT, deployed=None)


def downgrade() -> None:
    # What this package's agents wrote: runs and their steps, the findings Oversight opened (the
    # ledger blocks that recorded them stay), and the messages about serious reviews.
    op.execute(
        "DELETE FROM agent_steps WHERE run_id IN (SELECT r.id FROM agent_runs r "
        "JOIN agents a ON a.id = r.agent_id WHERE a.key = 'oversight' "
        "OR (a.key = 'audit' AND r.capability = 'audit_review'))"
    )
    op.execute(
        "DELETE FROM agent_runs WHERE agent_id = (SELECT id FROM agents WHERE key = 'oversight') "
        "OR (agent_id = (SELECT id FROM agents WHERE key = 'audit') "
        "AND capability = 'audit_review')"
    )
    op.execute("DELETE FROM security_findings WHERE detection = 'oversight_review'")
    op.execute("DELETE FROM notification_deliveries WHERE kind = 'oversight_serious'")
    op.execute("DELETE FROM notification_deliveries WHERE incident_id IS NULL")
    op.alter_column("notification_deliveries", "incident_id", nullable=False)

    op.drop_table("audit_report_items")
    op.drop_table("audit_findings")
    op.drop_index("ix_audit_reports_created", table_name="audit_reports")
    op.drop_table("audit_reports")
    op.drop_table("oversight_cursors")
    op.drop_index("ix_oversight_queue_decided", table_name="oversight_queue")
    op.drop_table("oversight_queue")
    op.drop_index("ix_oversight_reviews_incident", table_name="oversight_reviews")
    op.drop_index("ix_oversight_reviews_scope", table_name="oversight_reviews")
    op.drop_index("ix_oversight_reviews_reviewed", table_name="oversight_reviews")
    op.drop_table("oversight_reviews")

    _card("oversight", OLD_OVERSIGHT, deployed=False)
    op.execute("UPDATE agents SET last_heartbeat_at = NULL WHERE key = 'oversight'")
    _card("audit", OLD_AUDIT, deployed=None)
