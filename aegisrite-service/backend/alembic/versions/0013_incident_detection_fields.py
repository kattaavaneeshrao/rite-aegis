"""0013_incident_detection_fields

Phase 3, story 04 (detection plan 8.1): how the detection behind an incident was decided.

- `incidents.classification`: known_fault or new_anomaly, from the agent or the fallback;
- `incidents.confidence`: the agent's confidence, 0 to 1;
- `incidents.reasoning`: the agent's reasoning, shown on the Detection panel;
- `incidents.decided_by`: agent, fallback, or api (a detection posted by a person or script).
  Existing incidents were all raised through the API, so they read `api`.

Evidence lines stay in `diagnostic_pack.evidence`; platform rules U01 and U02 are written by the
pack sync, like every rule.

Revision ID: 0013_incident_detection_fields
Revises: 0012_signal_environments
Create Date: 2026-10-14 15:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0013_incident_detection_fields"
down_revision: str | None = "0012_signal_environments"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("incidents", sa.Column("classification", sa.String(length=16), nullable=True))
    op.add_column("incidents", sa.Column("confidence", sa.Float(), nullable=True))
    op.add_column("incidents", sa.Column("reasoning", sa.Text(), nullable=True))
    op.add_column(
        "incidents",
        sa.Column("decided_by", sa.String(length=16), nullable=False, server_default="api"),
    )
    op.create_check_constraint(
        "ck_incidents_classification",
        "incidents",
        "classification IS NULL OR classification IN ('known_fault', 'new_anomaly')",
    )
    op.create_check_constraint(
        "ck_incidents_decided_by", "incidents", "decided_by IN ('agent', 'fallback', 'api')"
    )
    op.create_check_constraint(
        "ck_incidents_confidence",
        "incidents",
        "confidence IS NULL OR (confidence >= 0 AND confidence <= 1)",
    )


def downgrade() -> None:
    op.drop_constraint("ck_incidents_confidence", "incidents", type_="check")
    op.drop_constraint("ck_incidents_decided_by", "incidents", type_="check")
    op.drop_constraint("ck_incidents_classification", "incidents", type_="check")
    op.drop_column("incidents", "decided_by")
    op.drop_column("incidents", "reasoning")
    op.drop_column("incidents", "confidence")
    op.drop_column("incidents", "classification")
