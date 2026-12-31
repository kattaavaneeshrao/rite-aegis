"""0039_admin_defined_setup

Nothing is set up in advance any more (the user's call, 18-Oct): an Admin registers each
application and creates its environments in the console, sets up the AI models and allows each
application's actions. This removes what earlier migrations seeded for the proof of concept:

- the RiteSync registration (migration 0002) with its three environments, its remediation
  control and allow-list (0007, 0021) and its feature flags (0007, 0011), but only where it was
  never used: no incident, saved map, draft or candidate refers to it. A database that used it
  keeps it, so nothing real is lost; `make reset` starts such a one empty.
- the stand-in AI model (0033), unlinked from the agents that had it.

The agents themselves are Aegis's own registry, not seeded examples, and stay.

Revision ID: 0039_admin_defined_setup
Revises: 0038_security
Create Date: 2026-10-18 23:30:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0039_admin_defined_setup"
down_revision: str | None = "0038_security"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STAND_IN_ID = "0f6a3c1e-5b7d-4e2a-9c41-8d2f7a6b0e01"
SEEDED = "(SELECT id FROM products WHERE key = 'RITESYNC')"
SEEDED_ENVS = f"(SELECT id FROM environments WHERE product_id = {SEEDED})"
# Anything that shows the seeded registration was used.
UNUSED = (
    "NOT EXISTS (SELECT 1 FROM incidents WHERE product = 'RITESYNC')"
    " AND NOT EXISTS (SELECT 1 FROM detection_candidates WHERE product = 'RITESYNC')"
    f" AND NOT EXISTS (SELECT 1 FROM map_versions WHERE environment_id IN {SEEDED_ENVS})"
    f" AND NOT EXISTS (SELECT 1 FROM map_drafts WHERE environment_id IN {SEEDED_ENVS})"
)


def upgrade() -> None:
    op.execute(
        f"""
        DO $$
        BEGIN
          IF EXISTS (SELECT 1 FROM products WHERE key = 'RITESYNC') AND {UNUSED} THEN
            DELETE FROM agent_controls WHERE product_id = {SEEDED};
            DELETE FROM feature_flags WHERE product_id = {SEEDED};
            DELETE FROM component_probes WHERE environment_id IN {SEEDED_ENVS};
            DELETE FROM environments WHERE product_id = {SEEDED};
            DELETE FROM actions WHERE product_id = {SEEDED};
            DELETE FROM rules WHERE product_id = {SEEDED};
            DELETE FROM products WHERE key = 'RITESYNC';
          END IF;
        END $$
        """
    )
    op.execute(
        f"UPDATE agents SET ai_model_id = NULL WHERE ai_model_id = CAST('{STAND_IN_ID}' AS uuid)"
    )
    op.execute(f"DELETE FROM ai_models WHERE id = CAST('{STAND_IN_ID}' AS uuid)")


def downgrade() -> None:
    # What was removed was set up data, not schema; an Admin sets it up again in the console.
    pass
