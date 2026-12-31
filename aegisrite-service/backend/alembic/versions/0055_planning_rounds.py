"""0055_planning_rounds

Aegis v2, package B4 (Planning): the agent answers with an action plan, a code change needed or
no plan, and a person's rejection can send it back to re-plan.

- `action_decisions`: `plan_kind` (action_plan, code_change_needed, no_plan; null on a
  pre-execution decision), `code_change`, `no_plan_reason`, `fit_score`, `tier` (the tier the
  gate was asked at), `round` (1 for the first plan, one more for each re-plan) and
  `instruction` (what the person who rejected the previous plan said). Proposals recorded before
  this revision are `action_plan` when they carry a plan and `no_plan` when they do not.
- `approvals.decision_instruction`: a rejection's instruction for Planning.
- timeline entries PLAN_PROPOSED, CODE_CHANGE_NEEDED, NO_PLAN, REPLAN_REQUESTED and
  PLANNING_ROUNDS_EXHAUSTED. (`AWAITING_CODE_FIX` was already an incident state.)
- A08 (restart a container, the test kit's fix for `make demo-outage`) joins the Planning agent's
  allow-list for RiteSync, as 0021 did for A01-A06 (POC seed; an Admin widens it in Governance).

Downgrade removes this revision's timeline entries (and the instructions), restores 0054's set
(which keeps DIAGNOSE_*), drops the columns, and takes A08 out of the allow-list again.
Chained after 0054 (Diagnose) so the migration history has one head.

Revision ID: 0055_planning_rounds
Revises: 0054_diagnose_scope
Create Date: 2026-10-29 19:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0055_planning_rounds"
down_revision: str | None = "0054_diagnose_scope"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

EVENT_TYPES = (
    "DETECTED",
    "DETECTION_GROUPED",
    "DECISION_RECORDED",
    "HELD",
    "RELEASED",
    "CLOSED",
    "RESOLUTION_RECORDED",
    "RESOLUTION_CATEGORISED",
    "APPROVAL_REQUESTED",
    "APPROVAL_DECIDED",
    "APPROVAL_ESCALATED",
    "APPROVAL_EXPIRED",
    "APPROVAL_CANCELLED",
    "ACTION_STARTED",
    "ACTION_SUCCEEDED",
    "ACTION_FAILED",
    "ACTION_REFUSED",
    "RESOLVED",
    "CONFIRMED",
    "SOLUTION_PROPOSED",
    "SOLUTION_REJECTED",
    "INCIDENT_ROUTED",
    "PLAN_REQUESTED",
    "MANUAL_TAKEN",
    # 0054 (B3 Diagnose)
    "DIAGNOSE_STARTED",
    "DIAGNOSE_COMPLETED",
    "DIAGNOSE_TIMED_OUT",
)
NEW_EVENT_TYPES = (
    "PLAN_PROPOSED",
    "CODE_CHANGE_NEEDED",
    "NO_PLAN",
    "REPLAN_REQUESTED",
    "PLANNING_ROUNDS_EXHAUSTED",
)
PLAN_KINDS = ("action_plan", "code_change_needed", "no_plan")


def _event_types(types: Sequence[str]) -> None:
    op.drop_constraint("ck_incident_events_type", "incident_events", type_="check")
    op.create_check_constraint(
        "ck_incident_events_type",
        "incident_events",
        f"type IN ({', '.join(repr(t) for t in types)})",
    )


def upgrade() -> None:
    op.add_column("action_decisions", sa.Column("plan_kind", sa.String(24), nullable=True))
    op.add_column("action_decisions", sa.Column("code_change", sa.Text(), nullable=True))
    op.add_column("action_decisions", sa.Column("no_plan_reason", sa.Text(), nullable=True))
    op.add_column("action_decisions", sa.Column("fit_score", sa.Float(), nullable=True))
    op.add_column("action_decisions", sa.Column("tier", sa.String(16), nullable=True))
    op.add_column(
        "action_decisions",
        sa.Column("round", sa.Integer(), nullable=False, server_default="1"),
    )
    op.add_column("action_decisions", sa.Column("instruction", sa.Text(), nullable=True))
    op.execute(
        "UPDATE action_decisions SET plan_kind = CASE WHEN plan IS NULL THEN 'no_plan' "
        "ELSE 'action_plan' END WHERE phase = 'proposal'"
    )
    op.create_check_constraint(
        "ck_action_decisions_plan_kind",
        "action_decisions",
        "plan_kind IS NULL OR plan_kind IN (" + ", ".join(repr(k) for k in PLAN_KINDS) + ")",
    )
    op.add_column("approvals", sa.Column("decision_instruction", sa.Text(), nullable=True))
    _event_types((*EVENT_TYPES, *NEW_EVENT_TYPES))
    # RITESYNC's environment-wide control of the Planning agent.
    op.execute(
        "UPDATE agent_controls SET allow_list = ARRAY(SELECT DISTINCT unnest(allow_list || "
        "ARRAY['A08']::varchar(16)[]) ORDER BY 1), "
        "updated_by = 'system:migration-0055' WHERE "
        "agent_id = (SELECT id FROM agents WHERE key = 'planning') "
        "AND product_id = (SELECT id FROM products WHERE key = 'RITESYNC') "
        "AND environment_id IS NULL"
    )


def downgrade() -> None:
    op.execute(
        "UPDATE agent_controls SET allow_list = ARRAY(SELECT unnest(allow_list) EXCEPT "
        "SELECT unnest(ARRAY['A08']::varchar(16)[]) ORDER BY 1)::varchar(16)[] WHERE "
        "agent_id = (SELECT id FROM agents WHERE key = 'planning') "
        "AND product_id = (SELECT id FROM products WHERE key = 'RITESYNC') "
        "AND environment_id IS NULL"
    )
    op.execute(
        sa.text("DELETE FROM incident_events WHERE type IN :types").bindparams(
            sa.bindparam("types", list(NEW_EVENT_TYPES), expanding=True)
        )
    )
    _event_types(EVENT_TYPES)
    op.drop_column("approvals", "decision_instruction")
    op.drop_constraint("ck_action_decisions_plan_kind", "action_decisions", type_="check")
    for column in (
        "instruction",
        "round",
        "tier",
        "fit_score",
        "no_plan_reason",
        "code_change",
        "plan_kind",
    ):
        op.drop_column("action_decisions", column)
