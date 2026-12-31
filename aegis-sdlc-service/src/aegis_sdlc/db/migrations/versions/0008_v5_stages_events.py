"""The v5 flow: the stages and event types of Pre QA, the environment issue, the deployment check, Post QA and
resolved. The check constraints of the earlier revisions do not allow them (0007_v5_flow widens the statuses).

Revision ID: 0008_v5_stages_events
Revises: 0007_v5_flow
Create Date: 2026-11-11
"""

from __future__ import annotations

from alembic import op

revision = "0008_v5_stages_events"
down_revision = "0007_v5_flow"
branch_labels = None
depends_on = None

# Written out on purpose (see 0001); a test compares them with aegis_sdlc.core.domain.
_STAGES = "'pre_qa', 'planner', 'qa', 'coder', 'tester', 'scanner', 'reviewer', 'publisher', 'deploy_checker', 'post_qa'"
_EVENT_TYPES = (
    "'accepted', 'rejected', 'needs_info', 'not_reproducible', 'environment_issue', 'pr_opened', 'done', "
    "'rework', 'merged', 'deployed', 'post_qa_failed', 'resolved', 'closed', 'failed', 'step'"
)

# what 0001, 0002 and 0005 allowed, for the downgrade
_OLD_STAGES = "'planner', 'qa', 'coder', 'tester', 'scanner', 'reviewer', 'publisher'"
_OLD_EVENT_TYPES = (
    "'accepted', 'rejected', 'needs_info', 'not_reproducible', 'pr_opened', 'done', 'rework', 'merged', "
    "'closed', 'failed', 'step'"
)


def _replace(table: str, name: str, condition: str) -> None:
    op.drop_constraint(name, table, type_="check")
    op.create_check_constraint(name, table, condition)


def upgrade() -> None:
    _replace("stage_runs", "ck_stage_runs_stage", f"stage IN ({_STAGES})")
    _replace("work_item_events", "ck_work_item_events_type", f"type IN ({_EVENT_TYPES})")


def downgrade() -> None:
    # a database holding any value the old lists lack cannot take this: the constraint creation fails
    _replace("work_item_events", "ck_work_item_events_type", f"type IN ({_OLD_EVENT_TYPES})")
    _replace("stage_runs", "ck_stage_runs_stage", f"stage IN ({_OLD_STAGES})")
