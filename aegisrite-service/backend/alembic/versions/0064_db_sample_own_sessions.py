"""0064_db_sample_own_sessions

The database cards' connection bar counts the whole server's sessions. `db_samples.own_sessions`
adds the sessions of the app's own login (null when it could not be counted), so the card can
say how many of them are the app's.

Downgrade: the column is dropped.
Chained after 0063_sdlc_oversight_watch.

Revision ID: 0064_db_sample_own_sessions
Revises: 0063_sdlc_oversight_watch
Create Date: 2026-11-12 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0064_db_sample_own_sessions"
down_revision: str | None = "0063_sdlc_oversight_watch"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("db_samples", sa.Column("own_sessions", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("db_samples", "own_sessions")
