"""0081_approval_decision_mac

A decided approval carries an HMAC over the decision and what it covers, made with a key that
is not in the database, so a row changed in PostgreSQL alone is never run as approved.
Approvals decided before this have no seal and are not executable automatically.

Revision ID: 0081_approval_decision_mac
Revises: 0080_incident_numbers
Create Date: 2026-12-01 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0081_approval_decision_mac"
down_revision: str | None = "0080_incident_numbers"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("approvals", sa.Column("decision_mac", sa.String(length=64), nullable=True))


def downgrade() -> None:
    op.drop_column("approvals", "decision_mac")
