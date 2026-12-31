"""The `step` event type: a short progress line per step of a stage's agent loop.

Revision ID: 0005_step_events
Revises: 0004_test_runs
Create Date: 2026-11-04
"""

from __future__ import annotations

from alembic import op

revision = "0005_step_events"
down_revision = "0004_test_runs"
branch_labels = None
depends_on = None

_OLD = (
    "'accepted', 'rejected', 'needs_info', 'not_reproducible', 'pr_opened', 'done', 'rework', 'merged', "
    "'closed', 'failed'"
)
_NEW = f"{_OLD}, 'step'"
_NAME = "ck_work_item_events_type"


def upgrade() -> None:
    op.drop_constraint(_NAME, "work_item_events", type_="check")
    op.create_check_constraint(_NAME, "work_item_events", f"type IN ({_NEW})")


def downgrade() -> None:
    # step events cannot satisfy the old list
    op.execute("DELETE FROM work_item_events WHERE type = 'step'")
    op.drop_constraint(_NAME, "work_item_events", type_="check")
    op.create_check_constraint(_NAME, "work_item_events", f"type IN ({_OLD})")
