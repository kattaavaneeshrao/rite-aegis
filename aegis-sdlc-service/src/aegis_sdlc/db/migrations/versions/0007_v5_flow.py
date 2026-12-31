"""v5 flow: the new work item statuses, the repository app profile, the audit ledger's incident key, and the sub ledger.

Revision ID: 0007_v5_flow
Revises: 0006_github_adapter
Create Date: 2026-11-11
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0007_v5_flow"
down_revision = "0006_github_adapter"
branch_labels = None
depends_on = None

# Written out on purpose (see 0001): a revision must not change when the application's constants do.
_STATUSES = (
    "'RECEIVED', 'REJECTED', 'ACCEPTED', 'PLANNING', 'NEEDS_INFO', 'WRITING_TEST', 'CODING', 'TESTING', "
    "'SCANNING', 'REVIEWING', 'PR_OPEN', 'DONE', 'MERGED', 'CLOSED', 'FAILED', 'CANCELLED', "
    "'PRE_QA', 'ENVIRONMENT_ISSUE', 'NOT_REPRODUCIBLE', 'DEPLOYING', 'POST_QA', 'RESOLVED'"
)
# what 0001 and 0002 allowed; the downgrade restores exactly this list
_OLD_STATUSES = (
    "'RECEIVED', 'REJECTED', 'ACCEPTED', 'PLANNING', 'NEEDS_INFO', 'WRITING_TEST', 'CODING', 'TESTING', "
    "'SCANNING', 'REVIEWING', 'PR_OPEN', 'DONE', 'MERGED', 'CLOSED', 'FAILED', 'CANCELLED'"
)
_SUB_LEDGER_STATUSES = "'open', 'resolved', 'closed', 'reopened', 'failed'"

_TS = sa.TIMESTAMP(timezone=True)
_NOW = sa.text("now()")


def upgrade() -> None:
    op.drop_constraint("ck_work_items_next_status", "work_items", type_="check")
    op.drop_constraint("ck_work_items_status", "work_items", type_="check")
    op.create_check_constraint("ck_work_items_status", "work_items", f"status IN ({_STATUSES})")
    op.create_check_constraint(
        "ck_work_items_next_status", "work_items", f"next_status IS NULL OR next_status IN ({_STATUSES})"
    )

    op.add_column("repositories", sa.Column("app_url", sa.Text))
    op.add_column("repositories", sa.Column("app_version_url", sa.Text))
    op.add_column(
        "repositories", sa.Column("app_write_allowed", sa.Boolean, nullable=False, server_default=sa.false())
    )
    op.add_column("repositories", sa.Column("app_auth_env", sa.Text))

    op.add_column("step_log", sa.Column("incident_key", sa.Text))
    # each entry takes the incident id of its work item; service-level entries (no work item) stay null
    op.execute(
        "UPDATE step_log s SET incident_key = w.incident_id FROM work_items w WHERE s.work_item_id = w.id"
    )
    op.create_index("ix_step_log_incident_key", "step_log", ["incident_key"])

    op.create_table(
        "sub_ledger",
        sa.Column("incident_key", sa.Text, primary_key=True),
        sa.Column("client_id", sa.Text, sa.ForeignKey("clients.id"), nullable=False),
        sa.Column("data", pg.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("status", sa.Text, nullable=False, server_default="open"),
        sa.Column("updated_at", _TS, nullable=False, server_default=_NOW),
        sa.CheckConstraint(f"status IN ({_SUB_LEDGER_STATUSES})", name="ck_sub_ledger_status"),
    )


def downgrade() -> None:
    op.drop_table("sub_ledger")
    op.drop_index("ix_step_log_incident_key", table_name="step_log")
    op.drop_column("step_log", "incident_key")
    for column in ("app_auth_env", "app_write_allowed", "app_version_url", "app_url"):
        op.drop_column("repositories", column)
    op.drop_constraint("ck_work_items_next_status", "work_items", type_="check")
    op.drop_constraint("ck_work_items_status", "work_items", type_="check")
    op.create_check_constraint("ck_work_items_status", "work_items", f"status IN ({_OLD_STATUSES})")
    op.create_check_constraint(
        "ck_work_items_next_status", "work_items", f"next_status IS NULL OR next_status IN ({_OLD_STATUSES})"
    )
