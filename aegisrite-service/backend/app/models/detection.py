"""Candidates and the decisions made on them (story 08, decisions G6, G7).

- `DetectionCandidate`: every candidate the pre-filter or a rule-free check raised, as received.
  The dismissal log, the audit, evaluation and the shadow week all read it.
- `DetectionDecision`: what was decided for a candidate, by the Detect agent or the fallback,
  and the incident it opened, if any.
- `DismissalReview` (story 15): a dismissal sampled for the weekly review, and the reviewer's
  verdict.
"""

import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    Index,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

CANDIDATE_STATUSES = ("pending", "incident", "dismissed", "refused")
DECISION_OUTCOMES = ("known_fault", "new_anomaly", "noise", "pending", "refused")
# Story 15: why a dismissal is in the review, and what the reviewer found.
SAMPLED_REASONS = ("low_confidence", "random")
REVIEW_VERDICTS = ("correct", "should_have_been_incident")
DECIDED_BY = ("agent", "fallback")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class DetectionCandidate(Base):
    __tablename__ = "detection_candidates"
    __table_args__ = (
        Index(
            "ix_detection_candidates_scope",
            "product",
            "environment",
            "status",
            "first_seen",
        ),
        Index("ix_detection_candidates_group", "group_key"),
        CheckConstraint(_in("status", CANDIDATE_STATUSES), name="ck_detection_candidates_status"),
    )

    id: Mapped[str] = mapped_column(String(26), primary_key=True)  # the candidate's ULID
    product: Mapped[str] = mapped_column(String(32), nullable=False)
    environment: Mapped[str] = mapped_column(String(32), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    rule_code: Mapped[str | None] = mapped_column(String(16), nullable=True)
    match: Mapped[str | None] = mapped_column(String(16), nullable=True)
    component: Mapped[str | None] = mapped_column(String(128), nullable=True)
    entity: Mapped[str | None] = mapped_column(String(128), nullable=True)
    group_key: Mapped[str] = mapped_column(String(255), nullable=False)
    first_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    persisted_minutes: Mapped[int] = mapped_column(Integer, nullable=False)
    # The candidate as it arrived on Kafka (candidate.v1.json): evidence, details and all.
    body: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    workflow_id: Mapped[str] = mapped_column(String(255), nullable=False)
    raised_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class DetectionDecision(Base):
    __tablename__ = "detection_decisions"
    __table_args__ = (
        Index("uq_detection_decisions_candidate", "candidate_id", "shadow", unique=True),
        Index("ix_detection_decisions_decided", "product", "environment", "decided_at"),
        CheckConstraint(_in("outcome", DECISION_OUTCOMES), name="ck_detection_decisions_outcome"),
        CheckConstraint(_in("decided_by", DECIDED_BY), name="ck_detection_decisions_decided_by"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    candidate_id: Mapped[str] = mapped_column(String(26), nullable=False)
    product: Mapped[str] = mapped_column(String(32), nullable=False)
    environment: Mapped[str] = mapped_column(String(32), nullable=False)
    workflow_id: Mapped[str] = mapped_column(String(255), nullable=False)
    decided_by: Mapped[str] = mapped_column(String(16), nullable=False)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    rule_code: Mapped[str | None] = mapped_column(String(16), nullable=True)
    entity: Mapped[str | None] = mapped_column(String(128), nullable=True)
    priority: Mapped[str | None] = mapped_column(String(16), nullable=True)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    reasoning: Mapped[str] = mapped_column(Text, nullable=False)
    # Why the agent didn't decide (paused, not deployed, timed out, unavailable), when it didn't.
    fallback_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    incident_workflow_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # From candidate raised to decision, for aegis_detection_decision_seconds.
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    # A decision recorded for comparison only (the shadow week, story 17).
    shadow: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    decided_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class DismissalReview(Base):
    """A dismissal sampled for the weekly review (story 15, detection plan 9)."""

    __tablename__ = "dismissal_reviews"
    __table_args__ = (
        CheckConstraint(
            f"sampled_reason IN ({', '.join(repr(v) for v in SAMPLED_REASONS)})",
            name="ck_dismissal_reviews_sampled_reason",
        ),
        CheckConstraint(
            f"verdict IS NULL OR verdict IN ({', '.join(repr(v) for v in REVIEW_VERDICTS)})",
            name="ck_dismissal_reviews_verdict",
        ),
        Index("uq_dismissal_reviews_decision", "decision_id", unique=True),
        Index("ix_dismissal_reviews_week", "product", "week"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    decision_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    candidate_id: Mapped[str] = mapped_column(String(26), nullable=False)
    product: Mapped[str] = mapped_column(String(32), nullable=False)
    environment: Mapped[str] = mapped_column(String(32), nullable=False)
    week: Mapped[date] = mapped_column(Date, nullable=False)  # the Monday it starts
    sampled_reason: Mapped[str] = mapped_column(String(16), nullable=False)
    verdict: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # For "should have been an incident": the known fault it was, if the reviewer knows.
    expected_rule: Mapped[str | None] = mapped_column(String(16), nullable=True)
    reviewer: Mapped[str | None] = mapped_column(String(128), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
