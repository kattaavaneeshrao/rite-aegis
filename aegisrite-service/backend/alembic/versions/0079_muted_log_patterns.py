"""0079_muted_log_patterns

An error pattern a person decided is noise is muted: it is still counted in Log Patterns, but
never opens an incident again until someone unmutes it. Who muted it, when and why are kept on
the pattern (and in the audit log).

Revision ID: 0079_muted_log_patterns
Revises: 0078_fault_suggestions
Create Date: 2026-11-30 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0079_muted_log_patterns"
down_revision: str | None = "0078_fault_suggestions"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("log_templates", sa.Column("muted_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("log_templates", sa.Column("muted_by", sa.String(255), nullable=True))
    op.add_column("log_templates", sa.Column("muted_reason", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("log_templates", "muted_reason")
    op.drop_column("log_templates", "muted_by")
    op.drop_column("log_templates", "muted_at")
