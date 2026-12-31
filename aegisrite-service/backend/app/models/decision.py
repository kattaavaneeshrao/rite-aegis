import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

GATE_OUTCOMES = ("HOLD", "SHADOW", "NEEDS_APPROVAL", "NO_ACTION", "RUN")
# Aegis v2 B4: what a proposal is (null on a pre-execution decision).
PLAN_KINDS = ("action_plan", "code_change_needed", "no_plan")


class ActionDecision(Base):
    """Every decision about a proposed action, with the full gate input.

    This is the shadow log reviewed before an environment leaves Shadow (BR-GOV-06). The
    workflow numbers proposals per incident, so a retried activity never records one twice.
    A `pre_execution` decision is the gate's last check before a call (TRD 6.4); its
    `decision_seq` is the action attempt, and a retried call records a fresh one.
    """

    __tablename__ = "action_decisions"
    __table_args__ = (
        Index(
            "uq_action_decisions_incident_proposal_seq",
            "incident_id",
            "decision_seq",
            unique=True,
            postgresql_where=text("phase = 'proposal'"),
        ),
        CheckConstraint(
            f"outcome IN ({', '.join(repr(o) for o in GATE_OUTCOMES)})",
            name="ck_action_decisions_outcome",
        ),
        CheckConstraint("phase IN ('proposal', 'pre_execution')", name="ck_action_decisions_phase"),
        CheckConstraint(
            f"plan_kind IS NULL OR plan_kind IN ({', '.join(repr(k) for k in PLAN_KINDS)})",
            name="ck_action_decisions_plan_kind",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    incident_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("incidents.id", ondelete="RESTRICT"), nullable=False
    )
    decision_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    agent_key: Mapped[str] = mapped_column(String(32), nullable=False)
    action_code: Mapped[str | None] = mapped_column(String(16), nullable=True)
    entity: Mapped[str] = mapped_column(String(128), nullable=False)
    phase: Mapped[str] = mapped_column(String(16), nullable=False)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    check_no: Mapped[int] = mapped_column(Integer, nullable=False)
    reason: Mapped[str] = mapped_column(String(64), nullable=False)
    would_be_outcome: Mapped[str | None] = mapped_column(String(16), nullable=True)
    would_be_check: Mapped[int | None] = mapped_column(Integer, nullable=True)
    would_be_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    policy_version: Mapped[str] = mapped_column(String(32), nullable=False)
    # Null only when Aegis decided without the gate (no mapped action, or invalid input).
    input: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    input_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    evaluated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    # A proposal's plan (story 21, G22): each step's code, name, filled parameters, preview and
    # the gate's answer for it. `action_code` is the first step's. Null before plans.
    plan: Mapped[list[dict[str, Any]] | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
    # Whether the plan fits the incident, as the agent's model judged it (story R-01,
    # app.remediation.fit); null for a decision with no plan, or from before the check.
    fit: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    # A proposal a person asked for, from a solution's recommended plan (migration 0024): who,
    # and which version. Decided at tier `approve`; that person can't approve it (G30).
    requested_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    solution_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Aegis v2 B4 (migration 0055): the Planning agent's answer. `plan_kind` says whether the
    # proposal is an action plan, a code change needed (the incident waits for people) or no
    # plan; `fit_score` and `tier` are the model's score and the tier the gate was asked at;
    # `round` is 1 for the first plan and counts each re-plan a person's rejection asked for,
    # with `instruction`, what that person said.
    plan_kind: Mapped[str | None] = mapped_column(String(24), nullable=True)
    code_change: Mapped[str | None] = mapped_column(Text, nullable=True)
    no_plan_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    fit_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    tier: Mapped[str | None] = mapped_column(String(16), nullable=True)
    round: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1", default=1)
    instruction: Mapped[str | None] = mapped_column(Text, nullable=True)
