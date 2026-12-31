"""0063_sdlc_oversight_watch

SDLC v5: Oversight watches a resolved code fix before the incident is closed.

- `sdlc_watches`: one row per work item whose `resolved` event started a watch (the error to look
  for, the merge, when it was deployed, when the watch ends, the last check, and how it ended:
  watching, closed, reopened or flagged).
- timeline entries OVERSIGHT_WATCH_STARTED, OVERSIGHT_WATCH_CLOSED, OVERSIGHT_WATCH_REOPENED and
  OVERSIGHT_WATCH_FLAGGED.

Downgrade: the new timeline entries are removed and the table is dropped.
Chained after 0062_sdlc_environment_resolved.

Revision ID: 0063_sdlc_oversight_watch
Revises: 0062_sdlc_environment_resolved
Create Date: 2026-11-12 10:00:00.000000

"""

import importlib.util
from collections.abc import Sequence
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0063_sdlc_oversight_watch"
down_revision: str | None = "0062_sdlc_environment_resolved"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_EVENT_TYPES = (
    "OVERSIGHT_WATCH_STARTED",
    "OVERSIGHT_WATCH_CLOSED",
    "OVERSIGHT_WATCH_REOPENED",
    "OVERSIGHT_WATCH_FLAGGED",
)
STATUSES = ("watching", "closed", "reopened", "flagged")


def _in(column: str, values: Sequence[str]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _types_0061() -> tuple[str, ...]:
    """The timeline types as 0062 left them (loaded from its files: one list, not two)."""
    here = Path(__file__).parent
    spec = importlib.util.spec_from_file_location("_rev_0061", here / "0061_sdlc_v5_events.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load the migration 0061_sdlc_v5_events.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # 0062_sdlc_environment_resolved added one more type after 0061
    return (*module._event_types(), *module.NEW_EVENT_TYPES, "CODE_FIX_ENVIRONMENT_RESOLVED")


def _event_check(types: Sequence[str]) -> None:
    op.drop_constraint("ck_incident_events_type", "incident_events", type_="check")
    op.create_check_constraint("ck_incident_events_type", "incident_events", _in("type", types))


def upgrade() -> None:
    op.create_table(
        "sdlc_watches",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "incident_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("incidents.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "sdlc_work_item_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("sdlc_work_items.id", ondelete="RESTRICT"),
            nullable=False,
            unique=True,
        ),
        sa.Column("workflow_id", sa.String(255), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("error_signature", sa.String(500), nullable=True),
        sa.Column("merge_sha", sa.String(64), nullable=True),
        sa.Column("pr_url", sa.Text(), nullable=True),
        sa.Column("deployed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("evidence", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("watch_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column("check_every_seconds", sa.Integer(), nullable=False),
        sa.Column("checks_done", sa.Integer(), nullable=False),
        sa.Column("last_check_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_check", postgresql.JSONB(), nullable=True),
        sa.Column("earlier_reopens", sa.Integer(), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("kb_written_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ledger_notified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.String(300), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(_in("status", STATUSES), name="ck_sdlc_watches_status"),
    )
    op.create_index("ix_sdlc_watches_incident", "sdlc_watches", ["incident_id", "created_at"])
    _event_check((*_types_0061(), *NEW_EVENT_TYPES))


def downgrade() -> None:
    op.execute(
        sa.text("DELETE FROM incident_events WHERE type IN :types").bindparams(
            sa.bindparam("types", list(NEW_EVENT_TYPES), expanding=True)
        )
    )
    op.drop_table("sdlc_watches")
    _event_check(_types_0061())
