"""Verify's records (Aegis v2 B6).

- `IncidentVerification`: one re-check of an incident after the product reported its action
  worked. It starts a quiet window (`window_seconds`), then Verify (plain code, no model) records
  each check: the rule stayed quiet, the box's probe answers, a database's figures are back within
  their baseline. `attempt` counts the incident's verifications (1, then 2 after Diagnose and
  Planning tried again).
- `FixRecord`: the record Verify's model drafts once an incident is verified, for a person to
  approve into the knowledge base (or reject). `pending`, then `approved` or `rejected`; an
  approved one is pushed to the knowledge base (`kb_pushed`), retried while that is unavailable.
"""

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
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin

VERIFICATION_STATES = ("checking", "verified", "failed", "cancelled")
VERIFICATION_NEXT = ("resolved", "retry_diagnose", "waiting_for_people")
CHECK_KINDS = ("rule_quiet", "probe", "database")
CHECK_STATUSES = ("ok", "failed", "not_applicable", "pending")
FIX_RECORD_STATUSES = ("pending", "approved", "rejected")
FIX_RECORD_DRAFTERS = ("verify", "fallback")
FIX_RESOLUTION_TYPES = ("action", "manual", "code_fix")
FIX_OUTCOMES = ("verified",)


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(value) for value in values)})"


class IncidentVerification(Base, TimestampMixin):
    __tablename__ = "incident_verifications"
    __table_args__ = (
        UniqueConstraint("incident_id", "attempt", name="uq_incident_verifications_attempt"),
        CheckConstraint(_in("state", VERIFICATION_STATES), name="ck_incident_verifications_state"),
        CheckConstraint(
            f"next IS NULL OR {_in('next', VERIFICATION_NEXT)}",
            name="ck_incident_verifications_next",
        ),
        CheckConstraint("window_seconds > 0", name="ck_incident_verifications_window"),
        Index("ix_incident_verifications_incident", "incident_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    incident_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("incidents.id", ondelete="RESTRICT"), nullable=False
    )
    # The action run whose success started this verification.
    action_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("action_runs.id", ondelete="SET NULL"), nullable=True
    )
    attempt: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    window_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # The incident's timeline number of VERIFY_STARTED: repeats of the rule after it count.
    start_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    # [{name, kind, status, detail}], in the order they were checked.
    checks: Mapped[list[dict[str, Any]]] = mapped_column(JSONB(), nullable=False, default=list)
    next: Mapped[str | None] = mapped_column(String(24), nullable=True)
    # Phase 6: the SDLC work item whose merged pull request started this verification (then
    # `action_run_id` is null).
    work_item_id: Mapped[str | None] = mapped_column(String(64), nullable=True)


class FixRecord(Base, TimestampMixin):
    __tablename__ = "fix_records"
    __table_args__ = (
        CheckConstraint(_in("status", FIX_RECORD_STATUSES), name="ck_fix_records_status"),
        CheckConstraint(_in("drafted_by", FIX_RECORD_DRAFTERS), name="ck_fix_records_drafted_by"),
        CheckConstraint(
            _in("resolution_type", FIX_RESOLUTION_TYPES), name="ck_fix_records_resolution_type"
        ),
        CheckConstraint(_in("verification_outcome", FIX_OUTCOMES), name="ck_fix_records_outcome"),
        CheckConstraint(
            "status = 'pending' OR (decided_by IS NOT NULL AND decided_at IS NOT NULL)",
            name="ck_fix_records_decided",
        ),
        Index("ix_fix_records_status", "status", "drafted_at"),
        Index("ix_fix_records_product", "product", "environment"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # One record per incident: a retried draft finds the first.
    incident_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("incidents.id", ondelete="RESTRICT"),
        unique=True,
        nullable=False,
    )
    verification_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("incident_verifications.id", ondelete="SET NULL"),
        nullable=True,
    )
    incident_ref: Mapped[str] = mapped_column(String(64), nullable=False)
    product: Mapped[str] = mapped_column(String(64), nullable=False)
    environment: Mapped[str] = mapped_column(String(32), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    root_cause: Mapped[str] = mapped_column(Text, nullable=False)
    resolution: Mapped[str] = mapped_column(Text, nullable=False)
    resolution_type: Mapped[str] = mapped_column(String(16), nullable=False)
    verification_outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    actions: Mapped[list[str]] = mapped_column(JSONB(), nullable=False, default=list)
    evidence_summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    drafted_by: Mapped[str] = mapped_column(String(16), nullable=False)
    # The model that drafted it, or why the fallback did ("no_model", "timeout", ...).
    drafted_note: Mapped[str | None] = mapped_column(String(300), nullable=True)
    drafted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    decided_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # The knowledge base push of an approved record: retried by a Celery task until it works.
    kb_pushed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    kb_pushed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    kb_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    kb_error: Mapped[str | None] = mapped_column(String(300), nullable=True)
