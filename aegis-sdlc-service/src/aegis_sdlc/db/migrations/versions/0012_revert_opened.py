"""The `revert_opened` event type: a person asked to revert a merged fix and the revert pull request is open.

Revision ID: 0012_revert_opened
Revises: 0011_host_webhooks
Create Date: 2026-11-12
"""

from __future__ import annotations

from alembic import op

revision = "0012_revert_opened"
down_revision: str | None = "0011_host_webhooks"
branch_labels = None
depends_on = None

# Written out on purpose (see 0001); a test compares it with aegis_sdlc.core.domain.
_EVENT_TYPES = (
    "'accepted', 'rejected', 'needs_info', 'not_reproducible', 'environment_issue', 'pr_opened', 'done', "
    "'rework', 'merged', 'deployed', 'post_qa_failed', 'resolved', 'closed', 'failed', 'revert_opened', 'step'"
)
# what 0008 allowed, for the downgrade
_OLD_EVENT_TYPES = (
    "'accepted', 'rejected', 'needs_info', 'not_reproducible', 'environment_issue', 'pr_opened', 'done', "
    "'rework', 'merged', 'deployed', 'post_qa_failed', 'resolved', 'closed', 'failed', 'step'"
)


def _replace(condition: str) -> None:
    op.drop_constraint("ck_work_item_events_type", "work_item_events", type_="check")
    op.create_check_constraint("ck_work_item_events_type", "work_item_events", condition)


def upgrade() -> None:
    _replace(f"type IN ({_EVENT_TYPES})")


def downgrade() -> None:
    # a database holding a `revert_opened` event cannot take this: the constraint creation fails
    _replace(f"type IN ({_OLD_EVENT_TYPES})")
