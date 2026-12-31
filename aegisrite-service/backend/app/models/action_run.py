import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin

ACTION_RUN_STATUSES = (
    "pending",  # prepared; waiting for approval or for the executor
    "running",  # the product accepted the call
    "succeeded",  # the product reported success: verified (decision E10)
    "failed",
    "refused",  # the last gate check didn't say RUN, so nothing was called
    "precondition_failed",  # the precondition no longer held, so nothing was called
    "abandoned",  # rejected, expired or cancelled before any call
)
# An action holds its entity from preparation until it finishes (decision E11).
LIVE_STATUSES = ("pending", "running")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(value) for value in values)})"


class ActionRun(Base, TimestampMixin):
    """One attempt to run one action for one incident (TRD 14.1 ops.action_run).

    The idempotency key `action:<incident>:<attempt>` is sent to the product, which must never
    run the same key twice (TRD 6.9).
    """

    __tablename__ = "action_runs"
    __table_args__ = (
        CheckConstraint(_in("status", ACTION_RUN_STATUSES), name="ck_action_runs_status"),
        # One live action per entity at a time (Architecture 4.6 rule 2, decision E11).
        Index(
            "uq_action_runs_live_entity",
            "product",
            "environment",
            "entity",
            unique=True,
            postgresql_where=text(_in("status", LIVE_STATUSES)),
        ),
        Index("ix_action_runs_started", "product", "environment", "started_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    incident_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("incidents.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    attempt: Mapped[int] = mapped_column(Integer, nullable=False)
    # Which step of the proposal's plan this runs, from 0 (story 21, G22).
    step: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0", default=0)
    approval_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("approvals.id", ondelete="RESTRICT"), nullable=True
    )
    action_code: Mapped[str] = mapped_column(String(16), nullable=False)
    product: Mapped[str] = mapped_column(String(64), nullable=False)
    environment: Mapped[str] = mapped_column(String(32), nullable=False)
    entity: Mapped[str] = mapped_column(String(128), nullable=False)
    parameters: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    # Why it ended as it did: the gate's reason, the product's problem code, and so on.
    reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # The gate's last check, just before the call (TRD 6.4).
    pre_execution_decision_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("action_decisions.id", ondelete="RESTRICT"), nullable=True
    )
    # Set just before the product is called. A retry that finds it set knows a call may have
    # reached the product.
    call_attempted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    execution_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    token_jti: Mapped[str | None] = mapped_column(String(64), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # What the product reported, with sensitive values redacted.
    detail: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
