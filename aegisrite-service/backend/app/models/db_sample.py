"""`DbSample`: one probe of a database box on a System Map, kept for 7 days (database
monitoring): whether it answered, how long signing in and `SELECT 1` took, and the sessions in
use against the limit. Written by the signals service; the baseline, the System Health page's
database cards and the commentary read them."""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, Index, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class DbSample(Base):
    __tablename__ = "db_samples"
    __table_args__ = (
        Index("ix_db_samples_component_at", "product", "environment", "component_id", "at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    product: Mapped[str] = mapped_column(String(32), nullable=False)
    environment: Mapped[str] = mapped_column(String(32), nullable=False)
    component_id: Mapped[str] = mapped_column(String(40), nullable=False)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ok: Mapped[bool] = mapped_column(Boolean, nullable=False)
    connect_ms: Mapped[int | None] = mapped_column(Integer)
    query_ms: Mapped[int | None] = mapped_column(Integer)
    sessions_used: Mapped[int | None] = mapped_column(Integer)
    sessions_max: Mapped[int | None] = mapped_column(Integer)
    # Of the server sessions in sessions_used, those of the app's own login.
    own_sessions: Mapped[int | None] = mapped_column(Integer)
    detail: Mapped[str | None] = mapped_column(Text)


class DbActivity(Base):
    """The latest sessions and slowest queries of a database box (Aegis v2 B3), read with the box's
    read-only user on its probe, from the engine's own catalogue views. One row per box, replaced
    on every probe that collected it; the Diagnose agent's `db_activity` tool reads it. Query text
    is stripped of its literals and redacted before it is stored. `note` says why a part is empty
    (the user lacks the grant, the engine's view is off)."""

    __tablename__ = "db_activity"
    __table_args__ = (
        Index("uq_db_activity_key", "product", "environment", "component_id", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    product: Mapped[str] = mapped_column(String(32), nullable=False)
    environment: Mapped[str] = mapped_column(String(32), nullable=False)
    component_id: Mapped[str] = mapped_column(String(40), nullable=False)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    sessions: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    slow_queries: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    note: Mapped[str | None] = mapped_column(Text)
