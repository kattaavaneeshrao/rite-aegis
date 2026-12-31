"""0004_feature_flags

Feature flags per product and environment, so every new behaviour can be switched on for
one environment at a time (definition of done). The most specific row wins; a feature with
no matching row is off. Flags are seeded by the migration of the story that uses them.

Revision ID: 0004_feature_flags
Revises: 0003_audit_actor_and_injected
Create Date: 2026-10-11 23:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0004_feature_flags"
down_revision: str | None = "0003_audit_actor_and_injected"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "feature_flags",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("flag", sa.String(length=64), nullable=False),
        sa.Column(
            "product_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "products.id", name="fk_feature_flags_product_id_products", ondelete="CASCADE"
            ),
            nullable=True,
        ),
        sa.Column(
            "environment_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "environments.id",
                name="fk_feature_flags_environment_id_environments",
                ondelete="CASCADE",
            ),
            nullable=True,
        ),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("updated_by", sa.String(length=128), nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    # NULLS NOT DISTINCT (PostgreSQL 15+) so there is only one global row per flag.
    op.create_index(
        "uq_feature_flags_scope",
        "feature_flags",
        ["flag", "product_id", "environment_id"],
        unique=True,
        postgresql_nulls_not_distinct=True,
    )


def downgrade() -> None:
    op.drop_index("uq_feature_flags_scope", table_name="feature_flags")
    op.drop_table("feature_flags")
