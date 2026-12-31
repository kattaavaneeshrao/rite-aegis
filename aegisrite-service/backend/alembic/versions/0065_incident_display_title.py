"""0065_incident_display_title

Incident page UX: once Diagnose has explained an incident, it gets a short display title taken
from the diagnosis (`incidents.display_title`, at most 80 characters). `incidents.title` stays
the detection's own title.

Downgrade drops the column.

Revision ID: 0065_incident_display_title
Revises: 0064_db_sample_own_sessions
Create Date: 2026-11-12 14:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0065_incident_display_title"
down_revision: str | None = "0064_db_sample_own_sessions"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("incidents", sa.Column("display_title", sa.String(length=80), nullable=True))


def downgrade() -> None:
    op.drop_column("incidents", "display_title")
