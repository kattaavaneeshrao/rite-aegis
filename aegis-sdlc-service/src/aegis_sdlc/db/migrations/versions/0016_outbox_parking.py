"""Parking a work item's events that cannot be delivered, and re-sending lost graph wake-ups.

- `work_item_events.parked_at`: set on every undelivered event of a work item once its oldest one failed for 72 hours
  or 50 attempts; the sweep stops trying them (and later events of the item keep waiting behind them, in order) until
  an operator replays them (`aegis-sdlc events replay`).
- `work_items.wake_at`: when the item's graph is to be woken again (its decider's model gave no decision); the tick
  sends that wake-up, so a lost one does not leave the item waiting. (Here, not in 0015: 0015 is already applied on
  databases upgraded from main.)

Revision ID: 0016_outbox_parking
Revises: 0015_graph_orchestration
Create Date: 2026-11-26
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0016_outbox_parking"
down_revision: str | None = "0015_graph_orchestration"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("work_item_events", sa.Column("parked_at", sa.TIMESTAMP(timezone=True)))
    op.add_column("work_items", sa.Column("wake_at", sa.TIMESTAMP(timezone=True)))


def downgrade() -> None:
    op.drop_column("work_items", "wake_at")
    op.drop_column("work_item_events", "parked_at")
