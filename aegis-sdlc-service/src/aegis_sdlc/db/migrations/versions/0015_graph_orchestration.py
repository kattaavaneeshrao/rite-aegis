"""The LangGraph orchestration: signals kept for a busy work item, runs the Supervisor deferred, and once-only decisions.

- `item_inbox`: an outside signal (CI result, merge, change request, answer, ...) kept for the work item's graph until
  the Supervisor sees it; `taken_at` is set when the graph took it.
- `work_items.wait_until`: a run the Supervisor deferred ("check the deployment again in 10 minutes"); `admit` leaves
  the item queued until then.
- `supervisor_memory`: lessons the Supervisor keeps when a work item ends, per repository and per incident, and reads
  when it decides for a later work item (memory across work items, outside the graph).
- `work_items.last_decision_id`: the last Supervisor or Dev Lead decision written on the item, so a graph step that
  runs again after a restart does not write it twice.
- `work_items.decider_waiting_since`: when the item started waiting for the Supervisor's or the Dev Lead's model (no
  decision: model down, or its decisions refused); cleared by the next decision. The item fails after
  `SDLC_DECIDER_GIVE_UP_HOURS`.
- `work_items.last_decision_at` and `item_inbox.handed_over_at`: with the graph switched off, the signals the graph has
  not acted on (not taken, or taken after its last decision) are applied by the v5 flow once, and marked.

LangGraph's own checkpoint tables are created by its checkpointer on first use (`AsyncPostgresSaver.setup`).

Revision ID: 0015_graph_orchestration
Revises: 0014_repository_apps
Create Date: 2026-11-23
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0015_graph_orchestration"
down_revision: str | None = "0014_repository_apps"
branch_labels = None
depends_on = None

_TS = sa.TIMESTAMP(timezone=True)


def upgrade() -> None:
    op.create_table(
        "item_inbox",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("work_item_id", pg.UUID(as_uuid=True), sa.ForeignKey("work_items.id"), nullable=False),
        sa.Column("signal", pg.JSONB, nullable=False),
        sa.Column("received_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.Column("taken_at", _TS),
    )
    op.create_index(
        "ix_item_inbox_waiting",
        "item_inbox",
        ["work_item_id", "id"],
        postgresql_where=sa.text("taken_at IS NULL"),
    )
    op.add_column("work_items", sa.Column("wait_until", _TS))
    op.add_column("work_items", sa.Column("last_decision_id", sa.Text))
    op.add_column("work_items", sa.Column("decider_waiting_since", _TS))
    op.add_column("work_items", sa.Column("last_decision_at", _TS))
    op.add_column("item_inbox", sa.Column("handed_over_at", _TS))
    op.create_table(
        "supervisor_memory",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("scope", sa.Text, nullable=False),
        sa.Column("key", sa.Text, nullable=False),
        sa.Column("lesson", sa.Text, nullable=False),
        sa.Column("work_item_id", pg.UUID(as_uuid=True), sa.ForeignKey("work_items.id")),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.text("now()")),
        sa.CheckConstraint("scope IN ('repository', 'incident')", name="ck_supervisor_memory_scope"),
    )
    op.create_index("ix_supervisor_memory_key", "supervisor_memory", ["scope", "key", "id"])


def downgrade() -> None:
    op.drop_index("ix_supervisor_memory_key", table_name="supervisor_memory")
    op.drop_table("supervisor_memory")
    op.drop_column("item_inbox", "handed_over_at")
    op.drop_column("work_items", "last_decision_at")
    op.drop_column("work_items", "decider_waiting_since")
    op.drop_column("work_items", "last_decision_id")
    op.drop_column("work_items", "wait_until")
    op.drop_index("ix_item_inbox_waiting", table_name="item_inbox")
    op.drop_table("item_inbox")
