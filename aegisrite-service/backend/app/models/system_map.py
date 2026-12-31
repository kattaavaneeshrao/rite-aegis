"""Each environment's System Map: its components, links and their settings (system-map-design.md).

- `MapVersion`: a saved map, numbered per environment. Never changed after it is saved; the
  newest is live. Its `body` holds components and links, never a secret.
- `MapDraft`: an Admin's draft of the next version, at most one per environment, with the
  Test connection results that Save checks.
- `MapSecret`: the live secret settings of a component, encrypted; `MapDraftSecret`: those the
  draft sets or clears (sealed is NULL), applied on Save.
- `ComponentProbe`: the last probe of each monitored component's address (story M-07).
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


def _environment_fk() -> ForeignKey:
    return ForeignKey("environments.id", ondelete="CASCADE")


class MapVersion(Base):
    __tablename__ = "map_versions"
    __table_args__ = (Index("uq_map_versions_number", "environment_id", "number", unique=True),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    environment_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), _environment_fk(), nullable=False
    )
    number: Mapped[int] = mapped_column(Integer, nullable=False)
    body: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    # component id -> the last passing test {ok, detail, at}: an integration's status on the
    # live map until it has a better signal.
    tests: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    saved_by: Mapped[str] = mapped_column(String(120), nullable=False)
    saved_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    reason: Mapped[str] = mapped_column(String(500), nullable=False)


class MapDraft(Base):
    __tablename__ = "map_drafts"

    environment_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), _environment_fk(), primary_key=True
    )
    # The saved version the draft started from; 0 for an environment with none yet.
    base_version: Mapped[int] = mapped_column(Integer, nullable=False)
    body: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    # component id -> {ok, detail, at, fingerprint}: a test counts only while the component's
    # settings still match the fingerprint it was run with.
    tests: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    # Bumped on every change; a write naming an older revision is refused (two Admins at once).
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_by: Mapped[str] = mapped_column(String(120), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class MapSecret(Base):
    __tablename__ = "map_secrets"
    __table_args__ = (
        Index("uq_map_secrets_field", "environment_id", "component_id", "field", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    environment_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), _environment_fk(), nullable=False
    )
    component_id: Mapped[str] = mapped_column(String(40), nullable=False)
    field: Mapped[str] = mapped_column(String(64), nullable=False)
    sealed: Mapped[str] = mapped_column(Text, nullable=False)
    hint: Mapped[str] = mapped_column(String(8), nullable=False)
    set_by: Mapped[str] = mapped_column(String(120), nullable=False)
    set_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class ComponentProbe(Base):
    """The last probe of a monitored component on a saved map (story M-07): whether its address
    answered, and since when it hasn't. Written by the signals service; the map's status reads
    it."""

    __tablename__ = "component_probes"
    __table_args__ = (
        Index("uq_component_probes_key", "environment_id", "component_id", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    environment_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), _environment_fk(), nullable=False
    )
    component_id: Mapped[str] = mapped_column(String(40), nullable=False)
    ok: Mapped[bool] = mapped_column(Boolean, nullable=False)
    detail: Mapped[str] = mapped_column(String(300), nullable=False)
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    # Failures in a row; 0 while it answers.
    failures: Mapped[int] = mapped_column(Integer, nullable=False)
    failing_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_ok_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # How often it is probed, so a reader can tell a stale result from a current one.
    interval_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # A database box only (story S-01): what its read-only user could change, empty when it can
    # only read, null when it can't be checked; the check's error; when it last ran.
    writes: Mapped[list[str] | None] = mapped_column(JSONB)
    writes_error: Mapped[str | None] = mapped_column(String(300))
    writes_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MapDraftSecret(Base):
    __tablename__ = "map_draft_secrets"
    __table_args__ = (
        Index("uq_map_draft_secrets_field", "environment_id", "component_id", "field", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    environment_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), _environment_fk(), nullable=False
    )
    component_id: Mapped[str] = mapped_column(String(40), nullable=False)
    field: Mapped[str] = mapped_column(String(64), nullable=False)
    # NULL: the draft clears this secret.
    sealed: Mapped[str | None] = mapped_column(Text)
    hint: Mapped[str] = mapped_column(String(8), nullable=False, default="")
    set_by: Mapped[str] = mapped_column(String(120), nullable=False)
    set_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
