import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin

APPROVAL_STATES = ("pending", "approved", "rejected", "expired", "cancelled")


class Approval(Base, TimestampMixin):
    """A request for a person to approve one action on one incident (BRD 6.5, TRD 6.3).

    Its ApprovalWorkflow (`approval:<id>`) is the only writer of its state: the first
    decision wins, and nobody who requested the action or raised the incident may decide it.
    """

    __tablename__ = "approvals"
    __table_args__ = (
        CheckConstraint(
            f"state IN ({', '.join(repr(s) for s in APPROVAL_STATES)})", name="ck_approvals_state"
        ),
        CheckConstraint(
            "state = 'pending' OR decided_at IS NOT NULL", name="ck_approvals_decided_at"
        ),
        CheckConstraint(
            "state NOT IN ('approved', 'rejected') "
            "OR (decided_by IS NOT NULL AND length(trim(decision_reason)) >= 3)",
            name="ck_approvals_decision_reason",
        ),
        Index(
            "ix_approvals_pending",
            "requested_at",
            postgresql_where=text("state = 'pending'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    incident_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("incidents.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    # The proposal decision that asked for approval.
    decision_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("action_decisions.id", ondelete="RESTRICT"), nullable=False
    )
    product: Mapped[str] = mapped_column(String(64), nullable=False)
    environment: Mapped[str] = mapped_column(String(32), nullable=False)
    action_code: Mapped[str] = mapped_column(String(16), nullable=False)
    entity: Mapped[str] = mapped_column(String(128), nullable=False)
    parameters: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    # The exact call the approver is agreeing to (BR-APR-01).
    preview: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    # The whole plan one approval covers (story 21, G22): each step's exact call, precondition
    # result, verification and rollback. `action_code`, `parameters` and `preview` are the
    # first step's. Null before plans.
    plan: Mapped[list[dict[str, Any]] | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
    # The proposal's check of whether the plan fits the incident (story R-01), for the approver.
    fit: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    # Why approval is needed: the gate's check and reason.
    gate_check: Mapped[int] = mapped_column(Integer, nullable=False)
    gate_reason: Mapped[str] = mapped_column(String(64), nullable=False)
    # Checked live against the product when the request opened; null if it couldn't be.
    precondition_ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    precondition_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    precondition_checked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    requested_by: Mapped[str] = mapped_column(String(128), nullable=False)
    # The person who raised the incident, if a person did, who may not approve it either.
    raised_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    decided_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Aegis v2 B4: a rejection's instruction for Planning, which re-plans with it.
    decision_instruction: Mapped[str | None] = mapped_column(Text, nullable=True)
    # HMAC of the decision and what it covers, made with a key outside the database
    # (services/approval_integrity.py). An approved approval without a valid one never runs.
    decision_mac: Mapped[str | None] = mapped_column(String(64), nullable=True)
    escalate_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    escalated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    workflow_id: Mapped[str] = mapped_column(String(255), nullable=False)
