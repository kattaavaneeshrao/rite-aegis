"""What the Assistant agent writes about an environment as a whole (console plan C7; stories
C-07, C-08), from facts only: open incidents, approvals, log patterns and services, never raw
lines.

- `HealthCommentary`: a few sentences on how the environment is doing, every
  COMMENTARY_EVERY_MINUTES, for the System Health page.
- `ShiftReport`: a handover for a shift, every SHIFT_REPORT_EVERY_HOURS or when someone asks.

`status` is `written`, or `unavailable` (the model couldn't answer) or `paused` (the Solution
agent is paused there), with the reason and no text: nothing is ever made up in its place.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, Index, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class HealthCommentary(Base):
    __tablename__ = "health_commentary"
    __table_args__ = (Index("ix_health_commentary_env", "product", "environment", "created_at"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    product: Mapped[str] = mapped_column(String(32), nullable=False)
    environment: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    text: Mapped[str | None] = mapped_column(Text)
    highlights: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    model: Mapped[str | None] = mapped_column(String(120))
    reason: Mapped[str | None] = mapped_column(String(300))
    facts_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ShiftReport(Base):
    __tablename__ = "shift_reports"
    __table_args__ = (Index("ix_shift_reports_env", "product", "environment", "created_at"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    product: Mapped[str] = mapped_column(String(32), nullable=False)
    environment: Mapped[str] = mapped_column(String(32), nullable=False)
    period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    period_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    summary: Mapped[str | None] = mapped_column(Text)
    action_items: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    # The facts the report was written from, so people can check it.
    facts: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    model: Mapped[str | None] = mapped_column(String(120))
    reason: Mapped[str | None] = mapped_column(String(300))
    # Who asked for it; null for the schedule.
    requested_by: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
