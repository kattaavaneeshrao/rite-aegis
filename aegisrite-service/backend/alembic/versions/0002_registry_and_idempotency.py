"""0002_registry_and_idempotency

Adds the product and environment registry, seeded with RiteSync and its three
environments, links every incident to it, and stores each incident's source event id
under a unique index so a repeated detection event never creates a second incident.

Existing incidents are backfilled: product and environment keys are upper-cased and
matched to the registry, and each gets a source event id of 'legacy-<incident id>'.
Downgrade drops the new tables and columns but leaves the upper-cased keys as they are.

Revision ID: 0002_registry_and_idempotency
Revises: 0001_initial_schema
Create Date: 2026-10-11 18:00:00.000000

"""
import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import context, op

revision: str = "0002_registry_and_idempotency"
down_revision: str | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# (key, display order, safe mode). Every environment starts in shadow mode (BR-APP-13);
# only LOCAL_STACK is a Safe Mode environment where sandbox faults may be injected.
RITESYNC_ENVIRONMENTS = [
    ("STALLION_PROD", 1, False),
    ("SUMMIT_PROD", 2, False),
    ("LOCAL_STACK", 3, True),
]


def upgrade() -> None:
    op.create_table(
        "products",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("key", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index("ix_products_key", "products", ["key"], unique=True)

    op.create_table(
        "environments",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "product_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "products.id", name="fk_environments_product_id_products", ondelete="RESTRICT"
            ),
            nullable=False,
        ),
        sa.Column("key", sa.String(length=32), nullable=False),
        sa.Column("display_order", sa.Integer(), nullable=False),
        sa.Column("mode", sa.String(length=16), nullable=False),
        sa.Column("safe_mode", sa.Boolean(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("product_id", "key", name="uq_environments_product_key"),
        sa.CheckConstraint(
            "mode IN ('shadow', 'supervised', 'autonomous')", name="ck_environments_mode"
        ),
    )
    op.create_index("ix_environments_product_id", "environments", ["product_id"])

    product_id = str(uuid.uuid4())
    op.execute(
        sa.text(
            "INSERT INTO products (id, key, name) VALUES (CAST(:id AS uuid), :key, :name)"
        ).bindparams(id=product_id, key="RITESYNC", name="RiteSync")
    )
    for env_key, display_order, safe_mode in RITESYNC_ENVIRONMENTS:
        op.execute(
            sa.text(
                "INSERT INTO environments (id, product_id, key, display_order, mode, safe_mode) "
                "VALUES (CAST(:id AS uuid), CAST(:product_id AS uuid), :key, :display_order, "
                "'shadow', :safe_mode)"
            ).bindparams(
                id=str(uuid.uuid4()),
                product_id=product_id,
                key=env_key,
                display_order=display_order,
                safe_mode=safe_mode,
            )
        )

    op.add_column("incidents", sa.Column("source_event_id", sa.String(length=64), nullable=True))
    op.add_column(
        "incidents", sa.Column("product_id", postgresql.UUID(as_uuid=True), nullable=True)
    )
    op.add_column(
        "incidents", sa.Column("environment_id", postgresql.UUID(as_uuid=True), nullable=True)
    )

    op.execute(
        "UPDATE incidents SET source_event_id = 'legacy-' || id::text "
        "WHERE source_event_id IS NULL"
    )
    op.execute("UPDATE incidents SET product = upper(product), environment = upper(environment)")
    op.execute(
        "UPDATE incidents AS i SET product_id = p.id, environment_id = e.id "
        "FROM products AS p JOIN environments AS e ON e.product_id = p.id "
        "WHERE p.key = i.product AND e.key = i.environment"
    )
    if not context.is_offline_mode():
        unmatched = (
            op.get_bind()
            .execute(sa.text("SELECT count(*) FROM incidents WHERE environment_id IS NULL"))
            .scalar_one()
        )
        if unmatched:
            raise RuntimeError(
                f"{unmatched} incident(s) name a product or environment that is not in the "
                "registry. Correct or delete those rows, then run the migration again."
            )

    op.alter_column("incidents", "source_event_id", nullable=False)
    op.alter_column("incidents", "product_id", nullable=False)
    op.alter_column("incidents", "environment_id", nullable=False)
    op.create_index(
        "ix_incidents_source_event_id", "incidents", ["source_event_id"], unique=True
    )
    op.create_index("ix_incidents_product_id", "incidents", ["product_id"])
    op.create_index("ix_incidents_environment_id", "incidents", ["environment_id"])
    op.create_foreign_key(
        "fk_incidents_product_id_products",
        "incidents",
        "products",
        ["product_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "fk_incidents_environment_id_environments",
        "incidents",
        "environments",
        ["environment_id"],
        ["id"],
        ondelete="RESTRICT",
    )


def downgrade() -> None:
    op.drop_constraint("fk_incidents_environment_id_environments", "incidents", type_="foreignkey")
    op.drop_constraint("fk_incidents_product_id_products", "incidents", type_="foreignkey")
    op.drop_index("ix_incidents_environment_id", table_name="incidents")
    op.drop_index("ix_incidents_product_id", table_name="incidents")
    op.drop_index("ix_incidents_source_event_id", table_name="incidents")
    op.drop_column("incidents", "environment_id")
    op.drop_column("incidents", "product_id")
    op.drop_column("incidents", "source_event_id")

    op.drop_index("ix_environments_product_id", table_name="environments")
    op.drop_table("environments")
    op.drop_index("ix_products_key", table_name="products")
    op.drop_table("products")
