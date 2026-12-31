"""0071_act_links

Signed action links in Teams cards and emails (Approve, Reject, Confirm resolved, Answer): one
row per link, holding the token's nonce so a link works once.

Downgrade drops the table.
Chained after 0063_sdlc_oversight_watch.

Revision ID: 0071_act_links
Revises: 0070_sdlc_revert
Create Date: 2026-11-12 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0071_act_links"
down_revision: str | None = "0070_sdlc_revert"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "act_links",
        sa.Column("nonce", sa.String(64), primary_key=True),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column("subject", sa.String(64), nullable=False),
        sa.Column("incident_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("channel", sa.String(8), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("used_by", sa.String(128), nullable=True),
    )
    op.create_index("ix_act_links_expires_at", "act_links", ["expires_at"])


def downgrade() -> None:
    op.drop_table("act_links")
