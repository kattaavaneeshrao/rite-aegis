"""0044_http_allowed_hosts

The hosts Aegis may reach over plain http, which an Admin allows in the console, with who and why
(the user's call, 19 Oct: kept in the database and changed there, not in .env). .env's
INTEGRATION_HTTP_ALLOWED_HOSTS stays for Aegis's own services in its stack.

Revision ID: 0044_http_allowed_hosts
Revises: 0043_plan_fit
Create Date: 2026-10-19 18:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0044_http_allowed_hosts"
down_revision: str | None = "0043_plan_fit"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "http_allowed_hosts",
        sa.Column("host", sa.String(length=253), primary_key=True),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("added_by", sa.String(length=254), nullable=False),
        sa.Column("added_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("host = lower(host)", name="ck_http_allowed_hosts_lower"),
    )


def downgrade() -> None:
    op.drop_table("http_allowed_hosts")
