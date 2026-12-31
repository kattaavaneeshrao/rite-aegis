"""0066_app_settings_overrides

Per-application settings an Admin overrides (one Settings area): the silence timeout, the probe
failures before a ticket, and Oversight's watch length and check interval. One row per product (all
its environments) or per environment; none means the server's .env value.

Revision ID: 0066_app_settings_overrides
Revises: 0065_incident_display_title
Create Date: 2026-11-12 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0066_app_settings_overrides"
down_revision: str | None = "0065_incident_display_title"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KEYS = (
    "silence_seconds",
    "probe_failures_before_incident",
    "sdlc_watch_seconds",
    "sdlc_watch_check_seconds",
)


def upgrade() -> None:
    op.create_table(
        "app_settings",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "product_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("products.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "environment_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("environments.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("key", sa.String(length=48), nullable=False),
        sa.Column("value", sa.Integer(), nullable=False),
        sa.Column("updated_by", sa.String(length=254), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "key IN (" + ", ".join(f"'{k}'" for k in KEYS) + ")", name="ck_app_settings_key"
        ),
        sa.CheckConstraint("value > 0", name="ck_app_settings_value"),
    )
    op.create_index(
        "uq_app_settings_product",
        "app_settings",
        ["product_id", "key"],
        unique=True,
        postgresql_where=sa.text("environment_id IS NULL"),
    )
    op.create_index(
        "uq_app_settings_environment",
        "app_settings",
        ["product_id", "environment_id", "key"],
        unique=True,
        postgresql_where=sa.text("environment_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_table("app_settings")
