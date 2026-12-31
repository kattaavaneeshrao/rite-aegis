"""0023_solution_investigation

Phase 3, story 23 (decision G21): the investigation loop for unknown anomalies.

- `incident_solutions.investigation`: on the investigation path, the timeline, the likely causes
  with the lines they rest on, and the tool steps taken. Null on the straight path.

Revision ID: 0023_solution_investigation
Revises: 0022_incident_solutions
Create Date: 2026-10-15 21:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0023_solution_investigation"
down_revision: str | None = "0022_incident_solutions"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "incident_solutions",
        sa.Column("investigation", postgresql.JSONB(none_as_null=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("incident_solutions", "investigation")
