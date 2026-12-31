"""0074_email_settings

The installation's email notification settings: one row an Admin sets in Settings, Notifications
(SMTP server, From address, default recipients, the kinds of event sent, whether the people
involved are also told). No row: the SMTP_* values of .env apply.

Downgrade drops the table (the SMTP_* values of .env apply again).

Revision ID: 0074_email_settings
Revises: 0072_registry_soft_delete
Create Date: 2026-11-18 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0074_email_settings"
down_revision: str | None = "0072_registry_soft_delete"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "notification_email_settings",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("host", sa.String(255), nullable=False),
        sa.Column("port", sa.Integer(), nullable=False),
        sa.Column("security", sa.String(8), nullable=False),
        sa.Column("username", sa.String(254), nullable=False),
        sa.Column("password_sealed", sa.Text(), nullable=True),
        sa.Column("password_hint", sa.String(8), nullable=False),
        sa.Column("sender", sa.String(254), nullable=False),
        sa.Column("recipients", postgresql.JSONB(), nullable=False),
        sa.Column("events", postgresql.JSONB(), nullable=False),
        sa.Column("include_involved", sa.Boolean(), nullable=False),
        sa.Column("min_priority", sa.String(8), nullable=False),
        sa.Column("updated_by", sa.String(254), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint("id = 1", name="ck_notification_email_settings_single"),
        sa.CheckConstraint(
            "security IN ('STARTTLS', 'TLS', 'None')",
            name="ck_notification_email_settings_security",
        ),
        sa.CheckConstraint("port BETWEEN 1 AND 65535", name="ck_notification_email_settings_port"),
    )


def downgrade() -> None:
    op.drop_table("notification_email_settings")
