"""0040_no_sample_paths

Aegis runs only on what an Admin sets up (the user's call, 19-Oct): no injected faults, no
replays, no mock fixes. This drops what only those paths used:

- `environments.safe_mode` (0002): the environment where sample faults could be injected.
- `environments.mock_actions` (0012): fixes sent to a mock of the product, not the product.
- `incidents.injected` (0003) and `detection_candidates.injected` (0016): marks on what came from
  an injected fault.
- the `serves` setting of Action endpoints and `replay_learns` of Loki sources, from every saved
  map and draft: an Action endpoint is the product's, and nothing replays.

Revision ID: 0040_no_sample_paths
Revises: 0039_admin_defined_setup
Create Date: 2026-10-19 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0040_no_sample_paths"
down_revision: str | None = "0039_admin_defined_setup"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Each component's values without the two settings, in the order the map had them.
STRIP_SETTINGS = """
    UPDATE {table} SET body = jsonb_set(body, '{{components}}', (
        SELECT coalesce(jsonb_agg(
            CASE WHEN jsonb_typeof(c -> 'values') = 'object'
                 THEN jsonb_set(c, '{{values}}', (c -> 'values') - 'serves' - 'replay_learns')
                 ELSE c END
            ORDER BY n), '[]'::jsonb)
        FROM jsonb_array_elements(body -> 'components') WITH ORDINALITY AS t(c, n)))
    WHERE jsonb_typeof(body -> 'components') = 'array'
"""


def upgrade() -> None:
    op.drop_column("environments", "safe_mode")
    op.drop_column("environments", "mock_actions")
    op.drop_column("incidents", "injected")
    op.drop_column("detection_candidates", "injected")
    for table in ("map_versions", "map_drafts"):
        op.execute(STRIP_SETTINGS.format(table=table))


def downgrade() -> None:
    # The map settings removed aren't put back: an endpoint without `serves` was the product's.
    false = sa.false()
    op.add_column(
        "detection_candidates",
        sa.Column("injected", sa.Boolean(), nullable=False, server_default=false),
    )
    op.add_column(
        "incidents", sa.Column("injected", sa.Boolean(), nullable=False, server_default=false)
    )
    op.add_column(
        "environments",
        sa.Column("mock_actions", sa.Boolean(), nullable=False, server_default=false),
    )
    op.add_column(
        "environments", sa.Column("safe_mode", sa.Boolean(), nullable=False, server_default=false)
    )
