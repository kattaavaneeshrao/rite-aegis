"""0070_sdlc_revert

SDLC revert: a person can ask the SDLC Service to open a pull request that reverts a merged fix
(`POST /incidents/{id}/sdlc/revert`).

- `sdlc_work_items.revert_pr_url` and `revert_pr_number`: the revert pull request, once open.
- timeline entries CODE_FIX_REVERT_REQUESTED (the person's step) and CODE_FIX_REVERT_OPENED (the
  service's `revert_opened` event).

Downgrade: the new timeline entries are removed and the columns are dropped.
Chained after 0064_db_sample_own_sessions.

Revision ID: 0070_sdlc_revert
Revises: 0069_ai_feedback
Create Date: 2026-11-12 14:00:00.000000

"""

import importlib.util
from collections.abc import Sequence
from pathlib import Path

import sqlalchemy as sa

from alembic import op

revision: str = "0070_sdlc_revert"
down_revision: str | None = "0069_ai_feedback"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_EVENT_TYPES = ("CODE_FIX_REVERT_REQUESTED", "CODE_FIX_REVERT_OPENED")


def _previous_types() -> tuple[str, ...]:
    """The timeline types as 0063 left them (loaded from its file: one list, not two)."""
    path = Path(__file__).with_name("0063_sdlc_oversight_watch.py")
    spec = importlib.util.spec_from_file_location("_rev_0063", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load the migration {path.name}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return (*module._types_0061(), *module.NEW_EVENT_TYPES)


def _event_check(types: Sequence[str]) -> None:
    listed = ", ".join(repr(v) for v in types)
    op.drop_constraint("ck_incident_events_type", "incident_events", type_="check")
    op.create_check_constraint("ck_incident_events_type", "incident_events", f"type IN ({listed})")


def upgrade() -> None:
    op.add_column("sdlc_work_items", sa.Column("revert_pr_url", sa.Text(), nullable=True))
    op.add_column("sdlc_work_items", sa.Column("revert_pr_number", sa.Integer(), nullable=True))
    _event_check((*_previous_types(), *NEW_EVENT_TYPES))


def downgrade() -> None:
    op.execute(
        sa.text("DELETE FROM incident_events WHERE type IN :types").bindparams(
            sa.bindparam("types", list(NEW_EVENT_TYPES), expanding=True)
        )
    )
    _event_check(_previous_types())
    op.drop_column("sdlc_work_items", "revert_pr_number")
    op.drop_column("sdlc_work_items", "revert_pr_url")
