"""0050_notification_deliveries

The Teams and Email notification boxes on a System Map: one row per message to one box about one
incident timeline event, inserted before the send so that nothing goes out twice, and kept to
retry a failed send (1, 2, 4 and 8 minutes later) and to show what was sent.

Revision ID: 0050_notification_deliveries
Revises: 0049_db_samples
Create Date: 2026-10-23 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0050_notification_deliveries"
down_revision: str | None = "0049_db_samples"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "notification_deliveries",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("event_id", sa.String(length=64), nullable=False),
        sa.Column("incident_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("product", sa.String(length=64), nullable=False),
        sa.Column("environment", sa.String(length=32), nullable=False),
        sa.Column("kind", sa.String(length=24), nullable=False),
        sa.Column("channel", sa.String(length=8), nullable=False),
        sa.Column("box_id", sa.String(length=40), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint(
            "event_id", "channel", "box_id", name="uq_notification_deliveries_event_channel_box"
        ),
        sa.CheckConstraint(
            "status IN ('sent', 'failed', 'gave_up')", name="ck_notification_deliveries_status"
        ),
        sa.CheckConstraint(
            "channel IN ('teams', 'email')", name="ck_notification_deliveries_channel"
        ),
    )
    op.create_index(
        "ix_notification_deliveries_retry",
        "notification_deliveries",
        ["next_attempt_at"],
        postgresql_where=sa.text("status = 'failed'"),
    )
    op.create_index(
        "ix_notification_deliveries_incident",
        "notification_deliveries",
        ["incident_id", "box_id"],
    )
    op.create_index(
        "ix_notification_deliveries_created_at", "notification_deliveries", ["created_at"]
    )


def downgrade() -> None:
    op.drop_table("notification_deliveries")
