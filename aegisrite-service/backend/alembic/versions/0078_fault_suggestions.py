"""0078_fault_suggestions

A known fault drafted from an unknown fault that was fixed: once its fix record is approved, or
the 7-day watch of its code fix closes with no recurrence, Aegis fills in a rule's values from
the incident, for a person to approve or reject under Catalog, Suggested faults. One per
incident.

Revision ID: 0078_fault_suggestions
Revises: 0077_unknown_fault_naming
Create Date: 2026-11-23 15:30:00.000000

"""

import importlib.util
from collections.abc import Sequence
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0078_fault_suggestions"
down_revision: str | None = "0077_unknown_fault_naming"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_EVENT_TYPES = (
    "FAULT_SUGGESTED",
    "FAULT_SUGGESTION_APPROVED",
    "FAULT_SUGGESTION_REJECTED",
    "FAULT_SUGGESTION_ADOPTED",
)


def _previous_types() -> tuple[str, ...]:
    """The timeline types as 0070 left them (loaded from its file: one list, not two)."""
    path = Path(__file__).with_name("0070_sdlc_revert.py")
    spec = importlib.util.spec_from_file_location("_rev_0070", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load the migration {path.name}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return (*module._previous_types(), *module.NEW_EVENT_TYPES)


def _event_check(types: Sequence[str]) -> None:
    listed = ", ".join(repr(v) for v in types)
    op.drop_constraint("ck_incident_events_type", "incident_events", type_="check")
    op.create_check_constraint("ck_incident_events_type", "incident_events", f"type IN ({listed})")


def upgrade() -> None:
    op.create_table(
        "fault_suggestions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "incident_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("incidents.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("product_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("product", sa.String(64), nullable=False),
        sa.Column("environment", sa.String(32), nullable=False),
        sa.Column("incident_ref", sa.String(64), nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("code", sa.String(8), nullable=False),
        sa.Column("draft", postgresql.JSONB(), nullable=False),
        sa.Column("cause", sa.Text(), nullable=False, server_default=""),
        sa.Column("resolution", sa.Text(), nullable=False, server_default=""),
        sa.Column("sample_lines", postgresql.JSONB(), nullable=False, server_default="[]"),
        sa.Column("drafted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("decided_by", sa.String(128), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision_reason", sa.String(500), nullable=True),
        sa.Column("rule_code", sa.String(8), nullable=True),
        sa.Column("adopted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'rejected', 'adopted')",
            name="ck_fault_suggestions_status",
        ),
        sa.CheckConstraint("source IN ('fix_record', 'watch')", name="ck_fault_suggestions_source"),
        sa.CheckConstraint(
            "status = 'pending' OR (decided_by IS NOT NULL AND decided_at IS NOT NULL)",
            name="ck_fault_suggestions_decided",
        ),
    )
    op.create_index(
        "ix_fault_suggestions_product_status",
        "fault_suggestions",
        ["product", "status", "drafted_at"],
    )
    _event_check((*_previous_types(), *NEW_EVENT_TYPES))


def downgrade() -> None:
    op.execute(
        sa.text("DELETE FROM incident_events WHERE type IN :types").bindparams(
            sa.bindparam("types", list(NEW_EVENT_TYPES), expanding=True)
        )
    )
    _event_check(_previous_types())
    op.drop_index("ix_fault_suggestions_product_status", table_name="fault_suggestions")
    op.drop_table("fault_suggestions")
