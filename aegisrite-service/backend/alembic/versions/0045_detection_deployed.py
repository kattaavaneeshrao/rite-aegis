"""0045_detection_deployed

The Detection agent has run in the worker since story 12, as DETECTION_AGENT_MODE says (shadow:
its verdicts are recorded beside the fallback's, which acts; live: they act), but its registry
row still said it wasn't deployed, as it was seeded in 0016, so the console showed "Not
deployed". It is deployed; with DETECTION_AGENT_MODE=off the Agents API says not deployed.

Revision ID: 0045_detection_deployed
Revises: 0044_http_allowed_hosts
Create Date: 2026-10-19 19:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0045_detection_deployed"
down_revision: str | None = "0044_http_allowed_hosts"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DESCRIPTION = (
    "Decides whether each candidate is a known fault, a new anomaly or noise, and opens an "
    "incident, a Suspected incident or a logged dismissal. In shadow mode its verdicts are "
    "recorded beside the fallback's, which acts; in live mode they act. Whenever it is paused, "
    "slow or unsure, the fallback decides."
)


def upgrade() -> None:
    # Plain SQL with a bound value, so the migration also renders offline.
    op.execute(
        sa.text(
            "UPDATE agents SET deployed = true, description = :description WHERE key = 'detection'"
        ).bindparams(description=DESCRIPTION)
    )


def downgrade() -> None:
    # The card's text isn't put back.
    op.execute("UPDATE agents SET deployed = false WHERE key = 'detection'")
