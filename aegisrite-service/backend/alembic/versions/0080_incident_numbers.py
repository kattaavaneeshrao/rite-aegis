"""0080_incident_numbers

An incident's id ends in its running number across Aegis, from the database, instead of six
random characters: INC-U01-202611240520-000042 is the 42nd incident Aegis has opened. The
sequence starts after the incidents already recorded, which keep their ids.

Revision ID: 0080_incident_numbers
Revises: 0079_muted_log_patterns
Create Date: 2026-11-30 16:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0080_incident_numbers"
down_revision: str | None = "0079_muted_log_patterns"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("CREATE SEQUENCE incident_number_seq AS bigint START 1")
    # The next number follows the incidents already recorded (the first is 1 on an empty one).
    op.execute(
        "SELECT setval('incident_number_seq', "
        "GREATEST((SELECT count(*) FROM incidents), 1), "
        "(SELECT count(*) FROM incidents) > 0)"
    )


def downgrade() -> None:
    op.execute("DROP SEQUENCE incident_number_seq")
