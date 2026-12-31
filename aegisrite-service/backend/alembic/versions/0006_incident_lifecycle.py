"""0006_incident_lifecycle

Incidents become workflow-driven (Phase 1, story 04):
- `severity` is renamed `priority` (BRD 6.4), and incidents gain tier, entity, grouping key,
  title, outcome, close reason, first and last seen, detection count and workflow ids;
- status takes the BRD 6.7 states, and at most one incident per grouping key may be open;
- `incident_events` holds every incident's timeline (BR-INC-03).

P0's incidents were raised without a workflow, so they are closed with close reason
`migrated` and given a DETECTED and a CLOSED timeline entry. The audit ledger is not touched.
Downgrade restores P0's columns, but P0 statuses on migrated rows become 'DETECTED'.

Revision ID: 0006_incident_lifecycle
Revises: 0005_rule_and_action_catalog
Create Date: 2026-10-12 10:00:00.000000

"""
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0006_incident_lifecycle"
down_revision: str | None = "0005_rule_and_action_catalog"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STATES = (
    "OPEN", "LOGGED_ONLY", "HELD", "AWAITING_APPROVAL", "EXECUTING", "HEALING", "AWAITING_DBA",
    "RESYNC_WINDOW", "INVESTIGATING", "FAILED", "AWAITING_CODE_FIX", "RESOLVED", "CLOSED",
)
OUTCOMES = ("pending", "would_run", "would_request_approval", "no_automatic_action", "held")
EVENT_TYPES = (
    "DETECTED", "DETECTION_GROUPED", "DECISION_RECORDED", "HELD", "RELEASED", "CLOSED",
    "RESOLUTION_RECORDED", "RESOLUTION_CATEGORISED",
)


def _in(column: str, values: Sequence[str]) -> str:
    return f"{column} IN ({', '.join(repr(value) for value in values)})"


def _new_columns() -> list[sa.Column[Any]]:
    return [
        sa.Column("entity", sa.String(length=128)),
        sa.Column("grouping_key", sa.String(length=255)),
        sa.Column("title", sa.String(length=255)),
        sa.Column("tier", sa.String(length=16)),
        sa.Column("outcome", sa.String(length=32)),
        sa.Column("close_reason", sa.String(length=32)),
        sa.Column("detection_count", sa.Integer()),
        sa.Column("first_seen_at", sa.DateTime(timezone=True)),
        sa.Column("last_seen_at", sa.DateTime(timezone=True)),
        sa.Column("closed_at", sa.DateTime(timezone=True)),
        sa.Column("workflow_id", sa.String(length=255)),
        sa.Column("workflow_run_id", sa.String(length=64)),
    ]


REQUIRED = (
    "entity", "grouping_key", "title", "tier", "outcome", "detection_count", "first_seen_at",
    "last_seen_at", "workflow_id", "workflow_run_id",
)


def upgrade() -> None:
    op.alter_column("incidents", "severity", new_column_name="priority")
    for column in _new_columns():
        op.add_column("incidents", column)

    # P0 raised only F01, an Auto-tier rule (BRD R4); none of these incidents has a workflow.
    op.execute(
        """
        UPDATE incidents SET
            entity = left(coalesce(nullif(diagnostic_pack->>'target_table', ''), 'unknown'), 128),
            title = summary,
            tier = 'auto',
            outcome = 'pending',
            detection_count = 1,
            first_seen_at = created_at,
            last_seen_at = created_at,
            closed_at = now(),
            close_reason = 'migrated',
            status = 'CLOSED',
            workflow_id = 'migrated:' || id::text,
            workflow_run_id = 'migrated'
        """
    )
    op.execute(
        "UPDATE incidents SET grouping_key = product || ':' || environment || ':' || rule_id "
        "|| ':' || entity"
    )
    op.execute(
        "UPDATE incidents SET priority = 'HIGH' "
        "WHERE priority NOT IN ('CRITICAL', 'HIGH', 'MEDIUM', 'LOW')"
    )
    for name in REQUIRED:
        op.alter_column("incidents", name, nullable=False)

    op.create_check_constraint("ck_incidents_status", "incidents", _in("status", STATES))
    op.create_check_constraint(
        "ck_incidents_priority", "incidents", _in("priority", ("CRITICAL", "HIGH", "MEDIUM", "LOW"))
    )
    op.create_check_constraint(
        "ck_incidents_tier", "incidents", _in("tier", ("auto", "approve", "human", "investigate"))
    )
    op.create_check_constraint("ck_incidents_outcome", "incidents", _in("outcome", OUTCOMES))
    op.create_check_constraint(
        "ck_incidents_close_reason",
        "incidents",
        "close_reason IS NULL OR "
        + _in("close_reason", ("fault_cleared", "closed_by_user", "migrated")),
    )
    op.create_index(
        "uq_incidents_open_grouping_key",
        "incidents",
        ["grouping_key"],
        unique=True,
        postgresql_where=sa.text("NOT (status IN ('RESOLVED', 'CLOSED'))"),
    )
    op.create_index("ix_incidents_environment_status", "incidents", ["environment_id", "status"])
    op.create_index("ix_incidents_first_seen_at", "incidents", ["first_seen_at"])

    op.create_table(
        "incident_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "incident_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "incidents.id", name="fk_incident_events_incident_id_incidents", ondelete="RESTRICT"
            ),
            nullable=False,
        ),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("type", sa.String(length=32), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("actor", sa.String(length=128), nullable=False),
        sa.Column("actor_type", sa.String(length=16), nullable=False),
        sa.Column("source_event_id", sa.String(length=64), nullable=True),
        sa.Column("data", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'")),
        sa.UniqueConstraint("incident_id", "seq", name="uq_incident_events_incident_seq"),
        sa.UniqueConstraint("source_event_id", name="uq_incident_events_source_event_id"),
        sa.CheckConstraint(_in("type", EVENT_TYPES), name="ck_incident_events_type"),
        sa.CheckConstraint(
            "actor_type IN ('user', 'system')", name="ck_incident_events_actor_type"
        ),
    )

    op.execute(
        """
        INSERT INTO incident_events
            (id, incident_id, seq, type, occurred_at, actor, actor_type, source_event_id, data)
        SELECT gen_random_uuid(), id, 1, 'DETECTED', created_at, 'system:migration', 'system',
               source_event_id, jsonb_build_object('summary', summary)
        FROM incidents
        """
    )
    op.execute(
        """
        INSERT INTO incident_events
            (id, incident_id, seq, type, occurred_at, actor, actor_type, data)
        SELECT gen_random_uuid(), id, 2, 'CLOSED', closed_at, 'system:migration', 'system',
               jsonb_build_object('close_reason', 'migrated',
                                  'reason', 'Raised before incident workflows existed')
        FROM incidents
        """
    )


def downgrade() -> None:
    op.drop_table("incident_events")
    op.drop_index("ix_incidents_first_seen_at", table_name="incidents")
    op.drop_index("ix_incidents_environment_status", table_name="incidents")
    op.drop_index("uq_incidents_open_grouping_key", table_name="incidents")
    for name in (
        "ck_incidents_close_reason",
        "ck_incidents_outcome",
        "ck_incidents_tier",
        "ck_incidents_priority",
        "ck_incidents_status",
    ):
        op.drop_constraint(name, "incidents", type_="check")
    for column in reversed(_new_columns()):
        op.drop_column("incidents", column.name)
    op.execute("UPDATE incidents SET status = 'DETECTED'")
    op.alter_column("incidents", "priority", new_column_name="severity")
