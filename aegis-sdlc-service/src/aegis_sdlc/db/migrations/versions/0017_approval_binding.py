"""One approval starts one work item, and the sub ledger belongs to one client.

- `work_items.approval_claimed` and a unique index on `(client_id, approval_id)` where it is true. Databases that
  already hold several items for one approval keep them all: only the oldest of each (client, approval) holds the
  approval (`approval_claimed` true), the later ones are marked false, so the index can be built without deleting
  history. New items default to true, so a second item for a used approval is refused by the index.
- `sub_ledger`'s key becomes `(client_id, incident_key)`: two clients may use the same incident key. Every existing
  row is already unique on `incident_key`, so it is unique on the pair too.

Revision ID: 0017_approval_binding
Revises: 0016_outbox_parking
Create Date: 2026-12-01
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0017_approval_binding"
down_revision: str | None = "0016_outbox_parking"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "work_items", sa.Column("approval_claimed", sa.Boolean, nullable=False, server_default=sa.true())
    )
    op.execute(
        """
        UPDATE work_items w SET approval_claimed = false
        FROM (
            SELECT id, row_number() OVER (
                PARTITION BY client_id, approval_id ORDER BY created_at, id
            ) AS place
            FROM work_items
        ) ranked
        WHERE w.id = ranked.id AND ranked.place > 1
        """
    )
    op.create_index(
        "uq_work_items_client_approval",
        "work_items",
        ["client_id", "approval_id"],
        unique=True,
        postgresql_where=sa.text("approval_claimed"),
    )
    op.drop_constraint("sub_ledger_pkey", "sub_ledger", type_="primary")
    op.create_primary_key("sub_ledger_pkey", "sub_ledger", ["client_id", "incident_key"])


def downgrade() -> None:
    # the old key is `incident_key` alone: a pair that shares one incident key with another client cannot go back
    op.drop_constraint("sub_ledger_pkey", "sub_ledger", type_="primary")
    op.create_primary_key("sub_ledger_pkey", "sub_ledger", ["incident_key"])
    op.drop_index("uq_work_items_client_approval", table_name="work_items")
    op.drop_column("work_items", "approval_claimed")
