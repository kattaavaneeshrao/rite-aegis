import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Index, SmallInteger, String
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class AuditBlock(Base):
    __tablename__ = "audit_blocks"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    sequence_number: Mapped[int] = mapped_column(
        BigInteger,
        unique=True,
        nullable=False,
        index=True,
    )
    timestamp: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )
    event_type: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        index=True,
    )
    # Who acted: a user's email, or "system:<name>" for a service. Required from hash
    # version 2 on; version 1 blocks predate it.
    actor: Mapped[str | None] = mapped_column(String(128))
    actor_type: Mapped[str | None] = mapped_column(String(16))
    # What the event is about, e.g. ("incident", "<incident id>").
    target_type: Mapped[str | None] = mapped_column(String(32))
    target_id: Mapped[str | None] = mapped_column(String(64))
    reason: Mapped[str | None] = mapped_column(String(500))
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB(),
        nullable=False,
    )
    hash_version: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    prev_hash: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
    )
    block_hash: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        unique=True,
        index=True,
    )

    __table_args__ = (
        Index("ix_audit_blocks_seq_hash", "sequence_number", "block_hash"),
        CheckConstraint(
            "actor_type IS NULL OR actor_type IN ('user', 'system')",
            name="ck_audit_blocks_actor_type",
        ),
        CheckConstraint(
            "hash_version = 1 OR (actor IS NOT NULL AND actor_type IS NOT NULL)",
            name="ck_audit_blocks_actor_required",
        ),
    )
