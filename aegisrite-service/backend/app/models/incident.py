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

from app.models.base import Base, TimestampMixin

# BRD 6.7. P1 reaches OPEN, LOGGED_ONLY, HELD and CLOSED; P2 adds AWAITING_APPROVAL, EXECUTING,
# FAILED and RESOLVED. The others arrive with later phases.
INCIDENT_STATES = (
    "OPEN",
    # Phase 3 (story 11, G10): opened with low confidence; nothing is proposed until someone
    # confirms it, and dismissing it closes it as a false positive.
    "SUSPECTED",
    "LOGGED_ONLY",
    "HELD",
    "AWAITING_APPROVAL",
    "EXECUTING",
    "HEALING",
    "AWAITING_DBA",
    "RESYNC_WINDOW",
    "INVESTIGATING",
    "FAILED",
    "AWAITING_CODE_FIX",
    # Aegis v2 B6: the product said the action worked; Verify re-checks over a quiet window
    # before the incident is resolved.
    "VERIFYING",
    "RESOLVED",
    "CLOSED",
)
TERMINAL_STATES = ("RESOLVED", "CLOSED")
# What Aegis did, or would have done, in plain terms. P1 has the first five; the rest follow an
# action through approval and execution (Phase 2).
OUTCOMES = (
    "pending",
    "would_run",
    "would_request_approval",
    "no_automatic_action",
    "held",
    "awaiting_approval",
    "rejected",
    "expired",
    "refused",
    "precondition_failed",
    "running",
    "ran_verified",
    "ran_failed",
    # Story 29 (G31): a person is doing it by hand.
    "in_hand",
)
CLOSE_REASONS = (
    "fault_cleared",
    "closed_by_user",
    "migrated",
    "approval_rejected",
    "action_verified",
    "dismissed",  # a Suspected incident someone dismissed (story 11)
    "manual_fix",  # done by hand, then Done with a note (story 29, G31)
    "code_fix_verified",  # a merged code fix that Verify confirmed (Phase 6)
)
# Phase 3 (story 04): how the detection behind an incident was decided.
CLASSIFICATIONS = ("known_fault", "new_anomaly")
DECIDED_BY = ("agent", "fallback", "api")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(value) for value in values)})"


class Incident(Base, TimestampMixin):
    """One occurrence of a rule firing on an entity, with everything that followed.

    Its state is a projection of its `incident_events` (TRD P6); the incident workflow keeps
    both in step, in one transaction per change.
    """

    __tablename__ = "incidents"
    __table_args__ = (
        Index("ix_incidents_rule_status", "rule_id", "status"),
        Index("ix_incidents_environment_status", "environment_id", "status"),
        Index("ix_incidents_first_seen_at", "first_seen_at"),
        # At most one open incident per grouping key, even under concurrent detections.
        Index(
            "uq_incidents_open_grouping_key",
            "grouping_key",
            unique=True,
            # TERMINAL_STATES, written out as fixed text (checked by tests/test_incident_model.py).
            postgresql_where=text("NOT (status IN ('RESOLVED', 'CLOSED'))"),
        ),
        CheckConstraint(_in("status", INCIDENT_STATES), name="ck_incidents_status"),
        CheckConstraint(
            _in("priority", ("CRITICAL", "HIGH", "MEDIUM", "LOW")), name="ck_incidents_priority"
        ),
        CheckConstraint(
            _in("tier", ("auto", "approve", "human", "investigate")), name="ck_incidents_tier"
        ),
        CheckConstraint(_in("outcome", OUTCOMES), name="ck_incidents_outcome"),
        CheckConstraint(
            f"close_reason IS NULL OR {_in('close_reason', CLOSE_REASONS)}",
            name="ck_incidents_close_reason",
        ),
        CheckConstraint(
            f"classification IS NULL OR {_in('classification', CLASSIFICATIONS)}",
            name="ck_incidents_classification",
        ),
        CheckConstraint(_in("decided_by", DECIDED_BY), name="ck_incidents_decided_by"),
        CheckConstraint(
            "confidence IS NULL OR (confidence >= 0 AND confidence <= 1)",
            name="ck_incidents_confidence",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    incident_key: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    # The detection event that raised this incident. Later detections are on its timeline.
    source_event_id: Mapped[str] = mapped_column(
        String(64), unique=True, nullable=False, index=True
    )
    rule_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    product_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("products.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    environment_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("environments.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    # Registry keys, kept alongside the foreign keys so reads need no join.
    product: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    environment: Mapped[str] = mapped_column(String(32), nullable=False)
    entity: Mapped[str] = mapped_column(String(128), nullable=False)
    grouping_key: Mapped[str] = mapped_column(String(255), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    summary: Mapped[str] = mapped_column(String(255), nullable=False)
    # A short title taken from the diagnosis once there is one (migration 0064); `title` stays the
    # detection's own.
    display_title: Mapped[str | None] = mapped_column(String(80), nullable=True)
    # The rule's default priority and tier when the incident was raised (BRD 6.4).
    priority: Mapped[str] = mapped_column(String(16), nullable=False)
    tier: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    outcome: Mapped[str] = mapped_column(String(32), nullable=False)
    close_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    diagnostic_pack: Mapped[dict[str, Any]] = mapped_column(JSONB(), nullable=False, default=dict)
    detection_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    workflow_id: Mapped[str] = mapped_column(String(255), nullable=False)
    workflow_run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # How the detection was decided (story 04): the Detect agent, the fallback, or the API.
    classification: Mapped[str | None] = mapped_column(String(16), nullable=True)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    reasoning: Mapped[str | None] = mapped_column(Text, nullable=True)
    decided_by: Mapped[str] = mapped_column(String(16), nullable=False, default="api")
    # Who it was routed to, from the product's owners list: an incident no known fault
    # explains, with no action recommended (story 23, migration 0024).
    owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    owner_contact: Mapped[str | None] = mapped_column(String(255), nullable=True)
