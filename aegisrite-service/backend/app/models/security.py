"""Security findings (story S-01): what Aegis's own checks found about an environment's logs,
databases and map settings, and what people decided.

- `SecurityFinding`: one open finding per environment, check and subject (a component, a box);
  seen again, it is updated, not repeated. It only informs: nothing is held because of it.
- `SecurityFindingEvent`: its history, opened to closed, with who did what.
- `SecurityCheck`: each check's state per environment, for the Coverage tab, and where the
  log-reading checks got to.
"""

import uuid
from datetime import datetime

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
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

SEVERITIES = ("low", "medium", "high", "critical")


class SecurityFinding(Base):
    __tablename__ = "security_findings"
    __table_args__ = (
        CheckConstraint(
            "severity IN ('low', 'medium', 'high', 'critical')", name="ck_security_severity"
        ),
        CheckConstraint("status IN ('open', 'closed')", name="ck_security_status"),
        # Seen again while open, a finding is updated rather than repeated.
        Index(
            "uq_security_findings_open",
            "product",
            "environment",
            "detection",
            "subject",
            unique=True,
            postgresql_where=text("status = 'open'"),
        ),
        Index("ix_security_findings_env", "product", "environment", "status", "last_seen"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    product: Mapped[str] = mapped_column(String(32), nullable=False)
    environment: Mapped[str] = mapped_column(String(32), nullable=False)
    detection: Mapped[str] = mapped_column(String(32), nullable=False)
    subject: Mapped[str] = mapped_column(String(128), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    # What it means, in a sentence, and the measured facts behind it (already redacted).
    verdict: Mapped[str] = mapped_column(Text, nullable=False)
    facts: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    assignee: Mapped[str | None] = mapped_column(String(128))
    escalated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # How many times it was seen: lines, failures, or checks that found it again.
    occurrences: Mapped[int] = mapped_column(Integer, nullable=False)
    first_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_by: Mapped[str | None] = mapped_column(String(128))
    close_reason: Mapped[str | None] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class SecurityFindingEvent(Base):
    __tablename__ = "security_finding_events"
    __table_args__ = (
        UniqueConstraint("finding_id", "seq", name="uq_security_finding_events_seq"),
        CheckConstraint(
            "kind IN ('opened', 'assigned', 'note', 'escalated', 'closed', 'reopened')",
            name="ck_security_event_kind",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    finding_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("security_findings.id", ondelete="CASCADE"), nullable=False
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    text: Mapped[str | None] = mapped_column(String(1000))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class SecurityCheck(Base):
    __tablename__ = "security_checks"
    __table_args__ = (
        UniqueConstraint("product", "environment", "detection", name="uq_security_checks"),
        CheckConstraint(
            "state IN ('running', 'no_source', 'not_checked', 'failed')",
            name="ck_security_check_state",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    product: Mapped[str] = mapped_column(String(32), nullable=False)
    environment: Mapped[str] = mapped_column(String(32), nullable=False)
    detection: Mapped[str] = mapped_column(String(32), nullable=False)
    # running: checked; no_source: nothing to check it on yet; not_checked: some of it can't be
    # checked (an engine without a read-only check); failed: the check itself failed.
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    detail: Mapped[str] = mapped_column(String(500), nullable=False)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # For the log-reading checks: the last signal line read (its ULID, so lines sort by time).
    cursor: Mapped[str | None] = mapped_column(String(26))
