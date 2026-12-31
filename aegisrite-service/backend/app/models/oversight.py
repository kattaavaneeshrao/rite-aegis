"""Oversight's reviews (Aegis v2 B7): the Oversight agent reads every decision and a model says
whether it looks right.

- `OversightReview`: one stored review of one decision (verdict ok, concern or serious, a reason,
  what was checked), and what a person said about it (agreed or disagreed). A decision is
  reviewed once: (`decision_table`, `decision_id`) is unique.
- `OversightQueue`: the decisions waiting for a review (the backlog). The schedule fills it from
  the decision tables, and takes from it oldest first, within the hourly cap.
- `OversightCursor`: how far each decision table has been read into the queue.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

VERDICTS = ("ok", "concern", "serious")
# Who made the decision. `gate` is the decision gate (policy), `person` a human.
REVIEW_AGENTS = ("detect", "diagnose", "planning", "verify", "gate", "person")
DECISION_KINDS = (
    "detection",
    "diagnosis",
    "plan",
    "gate",
    "approval",
    "rejection",
    "verify",
    "other",
)
HUMAN_VERDICTS = ("agreed", "disagreed")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class OversightReview(Base):
    __tablename__ = "oversight_reviews"
    __table_args__ = (
        UniqueConstraint("decision_table", "decision_id", name="uq_oversight_reviews_decision"),
        CheckConstraint(_in("verdict", VERDICTS), name="ck_oversight_reviews_verdict"),
        CheckConstraint(_in("agent", REVIEW_AGENTS), name="ck_oversight_reviews_agent"),
        CheckConstraint(_in("decision_kind", DECISION_KINDS), name="ck_oversight_reviews_kind"),
        CheckConstraint(
            f"human_verdict IS NULL OR {_in('human_verdict', HUMAN_VERDICTS)}",
            name="ck_oversight_reviews_human",
        ),
        Index("ix_oversight_reviews_reviewed", "reviewed_at"),
        Index("ix_oversight_reviews_scope", "product", "verdict", "reviewed_at"),
        Index("ix_oversight_reviews_incident", "incident_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    reviewed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    product: Mapped[str] = mapped_column(String(64), nullable=False)
    environment: Mapped[str] = mapped_column(String(32), nullable=False)
    incident_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("incidents.id", ondelete="SET NULL"), nullable=True
    )
    # The incident's key, kept beside its id so a review reads on its own.
    incident_ref: Mapped[str | None] = mapped_column(String(64), nullable=True)
    agent: Mapped[str] = mapped_column(String(16), nullable=False)
    decision_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    # The row that was reviewed: its table and its id (as text).
    decision_table: Mapped[str] = mapped_column(String(32), nullable=False)
    decision_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # The ledger block that records the decision, when one can be found.
    audit_block_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    decision_summary: Mapped[str] = mapped_column(Text, nullable=False)
    verdict: Mapped[str] = mapped_column(String(8), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    checks: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    human_verdict: Mapped[str | None] = mapped_column(String(10), nullable=True)
    human_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    human_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    human_note: Mapped[str | None] = mapped_column(Text, nullable=True)


class OversightQueue(Base):
    __tablename__ = "oversight_queue"
    __table_args__ = (Index("ix_oversight_queue_decided", "decided_at"),)

    decision_table: Mapped[str] = mapped_column(String(32), primary_key=True)
    decision_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    product: Mapped[str] = mapped_column(String(64), nullable=False)
    environment: Mapped[str] = mapped_column(String(32), nullable=False)
    incident_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    agent: Mapped[str] = mapped_column(String(16), nullable=False)
    decision_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    # When the decision was made; the queue is read oldest first.
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    enqueued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Facts the source keeps for building the context later (for example which timeline event).
    detail: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)


class OversightCursor(Base):
    __tablename__ = "oversight_cursors"

    source: Mapped[str] = mapped_column(String(32), primary_key=True)
    cursor_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    cursor_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
