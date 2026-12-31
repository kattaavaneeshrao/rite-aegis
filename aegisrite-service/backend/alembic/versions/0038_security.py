"""0038_security

Story S-01, Security: findings from Aegis's own checks of each environment (secrets in its logs,
sign-in failures, database accounts that can write, risky map settings), their history, each
check's state for the Coverage tab, and on each database box's probe what its read-only user
could change.

Revision ID: 0038_security
Revises: 0037_ask_map_setup
Create Date: 2026-10-18 22:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0038_security"
down_revision: str | None = "0037_ask_map_setup"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # The signals service checks, with each database box's probe, whether its read-only user
    # could change data; the security sweep reads it from here.
    op.add_column("component_probes", sa.Column("writes", postgresql.JSONB(), nullable=True))
    op.add_column(
        "component_probes", sa.Column("writes_error", sa.String(length=300), nullable=True)
    )
    op.add_column(
        "component_probes",
        sa.Column("writes_checked_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_table(
        "security_findings",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("product", sa.String(length=32), nullable=False),
        sa.Column("environment", sa.String(length=32), nullable=False),
        sa.Column("detection", sa.String(length=32), nullable=False),
        sa.Column("subject", sa.String(length=128), nullable=False),
        sa.Column("severity", sa.String(length=16), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("verdict", sa.Text(), nullable=False),
        sa.Column(
            "facts", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("assignee", sa.String(length=128), nullable=True),
        sa.Column("escalated", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("occurrences", sa.Integer(), nullable=False),
        sa.Column("first_seen", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen", sa.DateTime(timezone=True), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_by", sa.String(length=128), nullable=True),
        sa.Column("close_reason", sa.String(length=500), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "severity IN ('low', 'medium', 'high', 'critical')", name="ck_security_severity"
        ),
        sa.CheckConstraint("status IN ('open', 'closed')", name="ck_security_status"),
    )
    op.create_index(
        "uq_security_findings_open",
        "security_findings",
        ["product", "environment", "detection", "subject"],
        unique=True,
        postgresql_where=sa.text("status = 'open'"),
    )
    op.create_index(
        "ix_security_findings_env",
        "security_findings",
        ["product", "environment", "status", "last_seen"],
    )
    op.create_table(
        "security_finding_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "finding_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("security_findings.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("actor", sa.String(length=128), nullable=False),
        sa.Column("text", sa.String(length=1000), nullable=True),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("finding_id", "seq", name="uq_security_finding_events_seq"),
        sa.CheckConstraint(
            "kind IN ('opened', 'assigned', 'note', 'escalated', 'closed', 'reopened')",
            name="ck_security_event_kind",
        ),
    )
    op.create_table(
        "security_checks",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("product", sa.String(length=32), nullable=False),
        sa.Column("environment", sa.String(length=32), nullable=False),
        sa.Column("detection", sa.String(length=32), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("detail", sa.String(length=500), nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("cursor", sa.String(length=26), nullable=True),
        sa.UniqueConstraint("product", "environment", "detection", name="uq_security_checks"),
        sa.CheckConstraint(
            "state IN ('running', 'no_source', 'not_checked', 'failed')",
            name="ck_security_check_state",
        ),
    )


def downgrade() -> None:
    op.drop_table("security_checks")
    op.drop_table("security_finding_events")
    op.drop_index("ix_security_findings_env", table_name="security_findings")
    op.drop_index("uq_security_findings_open", table_name="security_findings")
    op.drop_table("security_findings")
    op.drop_column("component_probes", "writes_checked_at")
    op.drop_column("component_probes", "writes_error")
    op.drop_column("component_probes", "writes")
