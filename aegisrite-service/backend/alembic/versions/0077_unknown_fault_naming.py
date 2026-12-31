"""0077_unknown_fault_naming

An incident is a Known fault (a catalog rule matched) or an Unknown fault (the platform's U01 or
U02 raised it). The platform's rules were called "Unclassified anomaly" and "Anomaly storm"; they
are now "Unknown fault" and "Many unknown faults". The pack sync writes the new names on the next
registration or pack import; this renames them now for every application already registered.

An unknown fault's incident was titled "Unclassified anomaly on <entity>" (or "Anomaly storm on
<product>"); it is now titled by what was seen, its summary, until Diagnose's cause replaces it
on screen. Existing incidents with the old generated title get their summary as title, and a
storm's summary its new words. The downgrade puts the old names and generated titles back.

Revision ID: 0077_unknown_fault_naming
Revises: 0076_signal_lines_time_range
Create Date: 2026-11-23 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0077_unknown_fault_naming"
down_revision: str | None = "0076_signal_lines_time_range"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_U01_TAIL = (
    "an error type not seen in the last 24 hours, an error rate over three times its normal "
    "level, a table missing its expected load, a source that has gone silent, or a component on "
    "the System Map that stopped answering its probe."
)
_U02_TAIL = (
    "on one product within an hour: likely one underlying problem showing up in many places."
)
NEW = [
    {
        "code": "U01",
        "name": "Unknown fault",
        "signature": "Something is wrong that no known fault describes: " + _U01_TAIL,
        "version": "platform-3",
    },
    {
        "code": "U02",
        "name": "Many unknown faults",
        "signature": "More than 10 unknown faults " + _U02_TAIL,
        "version": "platform-3",
    },
]
OLD = [
    {
        "code": "U01",
        "name": "Unclassified anomaly",
        "signature": "Something is wrong that no rule describes: " + _U01_TAIL,
        "version": "platform-2",
    },
    {
        "code": "U02",
        "name": "Anomaly storm",
        "signature": "More than 10 unclassified anomalies " + _U02_TAIL,
        "version": "platform-2",
    },
]

RENAME = sa.text(
    "UPDATE rules SET name = :name, signature = :signature, pack_version = :version "
    "WHERE code = :code"
)
# The summary on one line, as the incident activity writes an unknown fault's title, is
# left(regexp_replace(btrim(summary), '\s+', ' ', 'g'), 255): written out in the SQL below.


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute(RENAME, NEW)
    # Only the title Aegis generated is replaced; a summary of a few characters keeps it.
    bind.execute(
        sa.text(
            "UPDATE incidents "
            "SET title = left(regexp_replace(btrim(summary), '\\s+', ' ', 'g'), 255) "
            "WHERE rule_id IN ('U01', 'U02') "
            "AND (title LIKE 'Unclassified anomaly on %' OR title LIKE 'Anomaly storm on %') "
            "AND length(btrim(summary)) >= 5"
        )
    )
    # A storm's summary (and so its new title) began "Anomaly storm on " (17 characters).
    bind.execute(
        sa.text(
            "UPDATE incidents "
            "SET title = left('Many unknown faults on ' || substr(title, 18), 255) "
            "WHERE rule_id = 'U02' AND title LIKE 'Anomaly storm on %'"
        )
    )
    bind.execute(
        sa.text(
            "UPDATE incidents SET summary = 'Many unknown faults on ' || substr(summary, 18) "
            "WHERE rule_id = 'U02' AND summary LIKE 'Anomaly storm on %'"
        )
    )


def downgrade() -> None:
    bind = op.get_bind()
    bind.execute(RENAME, OLD)
    bind.execute(
        sa.text(
            "UPDATE incidents SET title = left('Unclassified anomaly on ' || entity, 255) "
            "WHERE rule_id = 'U01' "
            "AND title = left(regexp_replace(btrim(summary), '\\s+', ' ', 'g'), 255)"
        )
    )
    bind.execute(
        sa.text(
            "UPDATE incidents SET title = left('Anomaly storm on ' || entity, 255) "
            "WHERE rule_id = 'U02' AND title LIKE 'Many unknown faults on %'"
        )
    )
    # "Many unknown faults on " is 23 characters.
    bind.execute(
        sa.text(
            "UPDATE incidents SET summary = 'Anomaly storm on ' || substr(summary, 24) "
            "WHERE rule_id = 'U02' AND summary LIKE 'Many unknown faults on %'"
        )
    )
