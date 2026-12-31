"""0005_rule_and_action_catalog

The rule and action catalogs (BR-GOV-07, BR-GOV-10, BR-APP-11). Rows come from product packs
in backend/packs/, loaded by `python -m app.cli sync-packs` when the backend starts, so this
migration creates the tables only.

Revision ID: 0005_rule_and_action_catalog
Revises: 0004_feature_flags
Create Date: 2026-10-12 09:00:00.000000

"""
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0005_rule_and_action_catalog"
down_revision: str | None = "0004_feature_flags"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _timestamps() -> list[sa.Column[Any]]:
    return [
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    ]


def upgrade() -> None:
    op.create_table(
        "rules",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "product_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("products.id", name="fk_rules_product_id_products", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("code", sa.String(length=16), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("component", sa.String(length=64), nullable=False),
        sa.Column("signature", sa.Text(), nullable=False),
        sa.Column("default_tier", sa.String(length=16), nullable=False),
        sa.Column("default_priority", sa.String(length=16), nullable=False),
        sa.Column("grouping_window_seconds", sa.Integer(), nullable=False),
        sa.Column("action_code", sa.String(length=16), nullable=True),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("pack_version", sa.String(length=32), nullable=False),
        *_timestamps(),
        sa.UniqueConstraint("product_id", "code", name="uq_rules_product_code"),
        sa.CheckConstraint(
            "default_tier IN ('auto', 'approve', 'human', 'investigate')",
            name="ck_rules_default_tier",
        ),
        sa.CheckConstraint(
            "default_priority IN ('CRITICAL', 'HIGH', 'MEDIUM', 'LOW')",
            name="ck_rules_default_priority",
        ),
        sa.CheckConstraint("grouping_window_seconds > 0", name="ck_rules_grouping_window"),
    )

    op.create_table(
        "actions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "product_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "products.id", name="fk_actions_product_id_products", ondelete="RESTRICT"
            ),
            nullable=False,
        ),
        sa.Column("code", sa.String(length=16), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("endpoint_path", sa.String(length=255), nullable=False),
        sa.Column("parameters_schema", postgresql.JSONB(), nullable=False),
        sa.Column("precondition", sa.Text(), nullable=False),
        sa.Column("verification", sa.Text(), nullable=False),
        sa.Column("rollback", sa.Text(), nullable=False),
        sa.Column("affected_systems", postgresql.ARRAY(sa.String(length=128)), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("pack_version", sa.String(length=32), nullable=False),
        *_timestamps(),
        sa.UniqueConstraint("product_id", "code", name="uq_actions_product_code"),
    )


def downgrade() -> None:
    op.drop_table("actions")
    op.drop_table("rules")
