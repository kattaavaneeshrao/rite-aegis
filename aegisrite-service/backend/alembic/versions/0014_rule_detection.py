"""0014_rule_detection

Phase 3, story 05 (decision G5): rules come from the knowledge-base fault catalog, with how the
pre-filter recognises each fault in log lines.

- `rules.detection`: the fault's detection block (conditions, entity, threshold, window). Null
  for the platform's U01 and U02, which the rule-free checks raise.

Revision ID: 0014_rule_detection
Revises: 0013_incident_detection_fields
Create Date: 2026-10-14 17:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0014_rule_detection"
down_revision: str | None = "0013_incident_detection_fields"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "rules", sa.Column("detection", postgresql.JSONB(astext_type=sa.Text()), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("rules", "detection")
