"""What the rule-free checks have learned about each product environment (story 07).

- `LogTemplate`: a log template (Drain, after masking) seen on a component, and when. An error
  template first seen less than NEW_ERROR_LOOKBACK_HOURS ago is a "new error type".
- `SignalBaseline`: a component's usual line and error rates per hour of day, learned while
  running. The spike and silence checks stay cold until it has seen ANOMALY_MIN_BASELINE_DAYS
  days (`samples`).
- `SignalLine`: recent normalised (already redacted) lines, for the console's log stream
  (console plan C2). Kept SIGNAL_LINES_RETENTION_HOURS; ids are the signals' ULIDs, so they
  sort by time and page with `after_id`.
"""

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Float, Index, Integer, String, Text, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class LogTemplate(Base):
    __tablename__ = "log_templates"
    __table_args__ = (
        Index(
            "uq_log_templates_key",
            "product",
            "environment",
            "component",
            "template_id",
            unique=True,
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    product: Mapped[str] = mapped_column(String(32), nullable=False)
    environment: Mapped[str] = mapped_column(String(32), nullable=False)
    component: Mapped[str] = mapped_column(String(128), nullable=False)
    # A stable id: the hash of the masked template text when it was first seen.
    template_id: Mapped[str] = mapped_column(String(16), nullable=False)
    template: Mapped[str] = mapped_column(Text, nullable=False)
    first_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    count: Mapped[int] = mapped_column(Integer, nullable=False)
    # A person decided it is noise: counted, never an incident again until unmuted.
    muted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    muted_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    muted_reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class SignalBaseline(Base):
    __tablename__ = "signal_baselines"
    __table_args__ = (
        Index(
            "uq_signal_baselines_key", "product", "environment", "component", "hour", unique=True
        ),
        CheckConstraint("hour >= 0 AND hour <= 23", name="ck_signal_baselines_hour"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    product: Mapped[str] = mapped_column(String(32), nullable=False)
    environment: Mapped[str] = mapped_column(String(32), nullable=False)
    component: Mapped[str] = mapped_column(String(128), nullable=False)
    hour: Mapped[int] = mapped_column(Integer, nullable=False)  # UTC hour of day
    lines_per_minute: Mapped[float] = mapped_column(Float, nullable=False)
    errors_per_minute: Mapped[float] = mapped_column(Float, nullable=False)
    # How many days of history went into it; the checks need ANOMALY_MIN_BASELINE_DAYS.
    samples: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class LogTemplateCount(Base):
    """Lines of one warn/error template in one UTC hour (console plan C3), for the console's
    Log Patterns view. Kept TEMPLATE_COUNT_DAYS; the count only ever goes up."""

    __tablename__ = "log_template_counts"
    __table_args__ = (
        Index(
            "uq_log_template_counts_key",
            "product",
            "environment",
            "component",
            "template_id",
            "hour",
            unique=True,
        ),
        Index("ix_log_template_counts_env_hour", "product", "environment", "hour"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    product: Mapped[str] = mapped_column(String(32), nullable=False)
    environment: Mapped[str] = mapped_column(String(32), nullable=False)
    component: Mapped[str] = mapped_column(String(128), nullable=False)
    template_id: Mapped[str] = mapped_column(String(16), nullable=False)
    hour: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # The template as it read then: Drain generalises a template as it sees more lines.
    template: Mapped[str] = mapped_column(Text, nullable=False)
    count: Mapped[int] = mapped_column(Integer, nullable=False)


class TableFreshness(Base):
    """When a table's last load finished, as the freshness check saw it (console plan C4). How
    often it should load comes from the pack's freshness.yaml at read time."""

    __tablename__ = "table_freshness"
    __table_args__ = (
        Index("uq_table_freshness_key", "product", "environment", "entity", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    product: Mapped[str] = mapped_column(String(32), nullable=False)
    environment: Mapped[str] = mapped_column(String(32), nullable=False)
    entity: Mapped[str] = mapped_column(String(128), nullable=False)
    last_load_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class SignalSource(Base):
    """A log source's (Loki connector's) state, written by the signals service on every status
    tick (console plan C5), so the API can show it."""

    __tablename__ = "signal_sources"
    __table_args__ = (Index("uq_signal_sources_key", "product", "environment", unique=True),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    product: Mapped[str] = mapped_column(String(32), nullable=False)
    environment: Mapped[str] = mapped_column(String(32), nullable=False)
    # starting, running, degraded, failed or stopped (aegis_connector.RunnerState).
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    events_published: Mapped[int] = mapped_column(Integer, nullable=False)
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(String(500))
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class SignalLine(Base):
    __tablename__ = "signal_lines"
    __table_args__ = (
        Index("ix_signal_lines_stream", "product", "environment", "id"),
        Index("ix_signal_lines_time", "time"),
        Index("ix_signal_lines_stream_time", "product", "environment", "time"),
    )

    id: Mapped[str] = mapped_column(String(26), primary_key=True)  # the signal's ULID
    product: Mapped[str] = mapped_column(String(32), nullable=False)
    environment: Mapped[str] = mapped_column(String(32), nullable=False)
    component: Mapped[str] = mapped_column(String(128), nullable=False)
    level: Mapped[str | None] = mapped_column(String(16))
    time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    entity: Mapped[str | None] = mapped_column(String(128))
    request_id: Mapped[str | None] = mapped_column(String(128))
    text: Mapped[str] = mapped_column(Text, nullable=False)
