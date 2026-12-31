"""The Audit agent's interval reviews (Aegis v2 B7): a report per run, with what it found and
what it looked at.

- `AuditReport`: one run: the period it covers, how many closed incidents it sampled, a summary
  and its status (`complete`, or `partial` when the model could not answer, so only what code
  counted is there and the period is reviewed again next time).
- `AuditFinding`: one thing the review found, with its severity and the incidents and ledger
  blocks it is about.
- `AuditReportItem`: what the run looked at: each sampled closed incident, the sample of Detect's
  dismissals and the Oversight reviews it weighed.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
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

from app.models.base import Base

REPORT_STATUSES = ("complete", "partial")
REPORT_TRIGGERS = ("schedule", "manual")
FINDING_SEVERITIES = ("info", "concern", "serious")
ITEM_KINDS = ("incident", "dismissal", "oversight_review")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class AuditReport(Base):
    __tablename__ = "audit_reports"
    __table_args__ = (
        CheckConstraint(_in("status", REPORT_STATUSES), name="ck_audit_reports_status"),
        CheckConstraint(_in("trigger", REPORT_TRIGGERS), name="ck_audit_reports_trigger"),
        Index("ix_audit_reports_created", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    period_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    sample_size: Mapped[int] = mapped_column(Integer, nullable=False)
    findings_count: Mapped[int] = mapped_column(Integer, nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(10), nullable=False)
    trigger: Mapped[str] = mapped_column(String(10), nullable=False, default="schedule")
    requested_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # Why it is partial, when it is.
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # What the code counted, for the trend: closed incidents in the period, dismissals sampled,
    # Oversight's verdicts by kind, how many a person agreed or disagreed with.
    stats: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)


class AuditFinding(Base):
    __tablename__ = "audit_findings"
    __table_args__ = (
        UniqueConstraint("report_id", "seq", name="uq_audit_findings_seq"),
        CheckConstraint(_in("severity", FINDING_SEVERITIES), name="ck_audit_findings_severity"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    report_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("audit_reports.id", ondelete="CASCADE"), nullable=False
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    severity: Mapped[str] = mapped_column(String(8), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    detail: Mapped[str] = mapped_column(Text, nullable=False)
    incident_ids: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    audit_block_ids: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)


class AuditReportItem(Base):
    __tablename__ = "audit_report_items"
    __table_args__ = (
        UniqueConstraint("report_id", "seq", name="uq_audit_report_items_seq"),
        CheckConstraint(_in("kind", ITEM_KINDS), name="ck_audit_report_items_kind"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    report_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("audit_reports.id", ondelete="CASCADE"), nullable=False
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    incident_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    # The incident's key, or the candidate's or review's id for the other kinds.
    ref: Mapped[str | None] = mapped_column(String(64), nullable=True)
    outcome: Mapped[str] = mapped_column(String(64), nullable=False)
    note: Mapped[str] = mapped_column(Text, nullable=False, default="")
