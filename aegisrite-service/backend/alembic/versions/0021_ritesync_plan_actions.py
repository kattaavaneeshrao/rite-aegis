"""0021_ritesync_plan_actions

Phase 3, story 21: RiteSync's remediation agent may propose A01-A06, the actions its error
document's plans use. Every one still goes through the gate, needs an approval in Supervised
mode, and runs only against the mock in Phase 1.

For the POC only (product owner, 15 Oct 2026). Later an Admin widens the list in Governance
instead, and this seed is dropped; a new application starts with an empty list
(register-product).

Revision ID: 0021_ritesync_plan_actions
Revises: 0020_plan_proposals
Create Date: 2026-10-15 16:05:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0021_ritesync_plan_actions"
down_revision: str | None = "0020_plan_proposals"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CONTROL = (
    "agent_id = (SELECT id FROM agents WHERE key = 'remediation') "
    "AND product_id = (SELECT id FROM products WHERE key = 'RITESYNC') "
    "AND environment_id IS NULL"
)


def upgrade() -> None:
    # Adds A02-A06 to whatever the list holds, keeping any an Admin added.
    op.execute(
        "UPDATE agent_controls SET allow_list = ARRAY(SELECT DISTINCT unnest(allow_list || "
        "ARRAY['A01','A02','A03','A04','A05','A06']::varchar(16)[]) ORDER BY 1), "
        f"updated_by = 'system:migration-0021' WHERE {CONTROL}"
    )


def downgrade() -> None:
    op.execute(
        "UPDATE agent_controls SET allow_list = ARRAY(SELECT unnest(allow_list) EXCEPT "
        "SELECT unnest(ARRAY['A02','A03','A04','A05','A06']) ORDER BY 1)::varchar(16)[] "
        f"WHERE {CONTROL}"
    )
