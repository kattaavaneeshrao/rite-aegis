"""0061_sdlc_v5_events

SDLC v5: the work item goes on after the merge (deploy, Post QA, resolved) and can end as not
reproducible or wait on its environment.

- `sdlc_work_items.status`: widened to 24 characters (ENVIRONMENT_ISSUE) and the check takes
  PRE_QA, ENVIRONMENT_ISSUE, NOT_REPRODUCIBLE, DEPLOYING, POST_QA and RESOLVED. MERGED is no
  longer final: the one-active-work-item index now covers MERGED, DEPLOYING and POST_QA too.
- timeline entries CODE_FIX_ENVIRONMENT_ISSUE, CODE_FIX_DEPLOYED, CODE_FIX_POST_QA_FAILED and
  CODE_FIX_RESOLVED.

Downgrade: the new timeline entries are removed; work items in a new status go back to the
nearest old one (MERGED for the post-merge ones, CODING for PRE_QA and ENVIRONMENT_ISSUE, FAILED
for NOT_REPRODUCIBLE), and the checks and the index are restored to 0059's. Chained after 0060.

Revision ID: 0061_sdlc_v5_events
Revises: 0060_sdlc_v5_agents
Create Date: 2026-11-11 16:00:00.000000

"""

import importlib.util
from collections.abc import Sequence
from pathlib import Path

import sqlalchemy as sa

from alembic import op

revision: str = "0061_sdlc_v5_events"
down_revision: str | None = "0060_sdlc_v5_agents"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_ACTIVE = ("SUBMITTING", "RECEIVED", "ACCEPTED", "NEEDS_INFO", "CODING", "PR_OPEN", "DONE")
OLD_TERMINAL = ("SUBMIT_FAILED", "REJECTED", "MERGED", "CLOSED", "FAILED", "CANCELLED")
NEW_ACTIVE = (
    "SUBMITTING",
    "RECEIVED",
    "ACCEPTED",
    "PRE_QA",
    "ENVIRONMENT_ISSUE",
    "NEEDS_INFO",
    "CODING",
    "PR_OPEN",
    "DONE",
    "MERGED",
    "DEPLOYING",
    "POST_QA",
)
NEW_TERMINAL = (
    "SUBMIT_FAILED",
    "REJECTED",
    "NOT_REPRODUCIBLE",
    "RESOLVED",
    "CLOSED",
    "FAILED",
    "CANCELLED",
)
NEW_EVENT_TYPES = (
    "CODE_FIX_ENVIRONMENT_ISSUE",
    "CODE_FIX_DEPLOYED",
    "CODE_FIX_POST_QA_FAILED",
    "CODE_FIX_RESOLVED",
)


def _in(column: str, values: Sequence[str]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _event_types() -> tuple[str, ...]:
    """The timeline types as 0059 left them (loaded from its file: one list, not two)."""
    path = Path(__file__).with_name("0059_sdlc_integration.py")
    spec = importlib.util.spec_from_file_location("_rev_0059", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load the migration {path.name}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return (*module.EVENT_TYPES, *module.NEW_EVENT_TYPES)


def _swap(active: Sequence[str], terminal: Sequence[str], width: int) -> None:
    op.drop_index("uq_sdlc_work_items_active_incident", table_name="sdlc_work_items")
    op.drop_constraint("ck_sdlc_work_items_status", "sdlc_work_items", type_="check")
    op.alter_column(
        "sdlc_work_items",
        "status",
        existing_type=sa.String(),
        type_=sa.String(width),
        existing_nullable=False,
    )
    op.create_check_constraint(
        "ck_sdlc_work_items_status", "sdlc_work_items", _in("status", (*active, *terminal))
    )
    op.create_index(
        "uq_sdlc_work_items_active_incident",
        "sdlc_work_items",
        ["incident_id"],
        unique=True,
        postgresql_where=sa.text(_in("status", active)),
    )


def _event_check(types: Sequence[str]) -> None:
    op.drop_constraint("ck_incident_events_type", "incident_events", type_="check")
    op.create_check_constraint("ck_incident_events_type", "incident_events", _in("type", types))


def upgrade() -> None:
    _swap(NEW_ACTIVE, NEW_TERMINAL, 24)
    _event_check((*_event_types(), *NEW_EVENT_TYPES))


def downgrade() -> None:
    op.execute(
        sa.text("DELETE FROM incident_events WHERE type IN :types").bindparams(
            sa.bindparam("types", list(NEW_EVENT_TYPES), expanding=True)
        )
    )
    op.execute(
        "UPDATE sdlc_work_items SET status = 'MERGED' "
        "WHERE status IN ('DEPLOYING', 'POST_QA', 'RESOLVED')"
    )
    op.execute(
        "UPDATE sdlc_work_items SET status = 'CODING' "
        "WHERE status IN ('PRE_QA', 'ENVIRONMENT_ISSUE')"
    )
    op.execute("UPDATE sdlc_work_items SET status = 'FAILED' WHERE status = 'NOT_REPRODUCIBLE'")
    _swap(OLD_ACTIVE, OLD_TERMINAL, 16)
    _event_check(_event_types())
