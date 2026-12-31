"""0062_sdlc_environment_resolved

SDLC v5: an operator confirms an environment issue is fixed
(`POST /incidents/{id}/sdlc/environment-resolved`), recorded as the timeline entry
CODE_FIX_ENVIRONMENT_RESOLVED.

Downgrade: the entries are removed and the check is restored to 0061's. Chained after 0061.

Revision ID: 0062_sdlc_environment_resolved
Revises: 0061_sdlc_v5_events
Create Date: 2026-11-12 10:00:00.000000

"""

import importlib.util
from collections.abc import Sequence
from pathlib import Path

import sqlalchemy as sa

from alembic import op

revision: str = "0062_sdlc_environment_resolved"
down_revision: str | None = "0061_sdlc_v5_events"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_EVENT_TYPES = ("CODE_FIX_ENVIRONMENT_RESOLVED",)


def _previous_types() -> tuple[str, ...]:
    """The timeline types as 0061 left them (loaded from its file: one list, not two)."""
    path = Path(__file__).with_name("0061_sdlc_v5_events.py")
    spec = importlib.util.spec_from_file_location("_rev_0061", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load the migration {path.name}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return (*module._event_types(), *module.NEW_EVENT_TYPES)


def _event_check(types: Sequence[str]) -> None:
    listed = ", ".join(repr(v) for v in types)
    op.drop_constraint("ck_incident_events_type", "incident_events", type_="check")
    op.create_check_constraint("ck_incident_events_type", "incident_events", f"type IN ({listed})")


def upgrade() -> None:
    _event_check((*_previous_types(), *NEW_EVENT_TYPES))


def downgrade() -> None:
    op.execute(
        sa.text("DELETE FROM incident_events WHERE type IN :types").bindparams(
            sa.bindparam("types", list(NEW_EVENT_TYPES), expanding=True)
        )
    )
    _event_check(_previous_types())
