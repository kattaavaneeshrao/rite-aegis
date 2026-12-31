"""0003_audit_actor_and_injected

Audit blocks gain who acted (actor, actor_type), what the event is about (target_type,
target_id) and why (reason), as BR-AUD-02 requires, plus the hash version each block was
written with. Existing blocks are version 1 and are left untouched: their actor stays
empty and they keep verifying with the version 1 formula. A check constraint requires an
actor on every block from version 2 on.

Incidents gain `injected`, marking sandbox faults injected on purpose (BR-SBX-03).

Revision ID: 0003_audit_actor_and_injected
Revises: 0002_registry_and_idempotency
Create Date: 2026-10-11 21:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0003_audit_actor_and_injected"
down_revision: str | None = "0002_registry_and_idempotency"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("audit_blocks", sa.Column("actor", sa.String(length=128), nullable=True))
    op.add_column("audit_blocks", sa.Column("actor_type", sa.String(length=16), nullable=True))
    op.add_column("audit_blocks", sa.Column("target_type", sa.String(length=32), nullable=True))
    op.add_column("audit_blocks", sa.Column("target_id", sa.String(length=64), nullable=True))
    op.add_column("audit_blocks", sa.Column("reason", sa.String(length=500), nullable=True))
    # Existing blocks take version 1 from the default; the default is then dropped so
    # every new block must state its version explicitly.
    op.add_column(
        "audit_blocks",
        sa.Column("hash_version", sa.SmallInteger(), nullable=False, server_default="1"),
    )
    op.alter_column("audit_blocks", "hash_version", server_default=None)
    op.create_check_constraint(
        "ck_audit_blocks_actor_type",
        "audit_blocks",
        "actor_type IS NULL OR actor_type IN ('user', 'system')",
    )
    op.create_check_constraint(
        "ck_audit_blocks_actor_required",
        "audit_blocks",
        "hash_version = 1 OR (actor IS NOT NULL AND actor_type IS NOT NULL)",
    )

    op.add_column(
        "incidents",
        sa.Column("injected", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("incidents", "injected")

    op.drop_constraint("ck_audit_blocks_actor_required", "audit_blocks", type_="check")
    op.drop_constraint("ck_audit_blocks_actor_type", "audit_blocks", type_="check")
    op.drop_column("audit_blocks", "hash_version")
    op.drop_column("audit_blocks", "reason")
    op.drop_column("audit_blocks", "target_id")
    op.drop_column("audit_blocks", "target_type")
    op.drop_column("audit_blocks", "actor_type")
    op.drop_column("audit_blocks", "actor")
