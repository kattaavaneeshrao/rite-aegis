"""How long Aegis keeps Ask Aegis conversations and the audit ledger, set by an Admin (21 Oct), and
where the ledger's verification starts once its oldest blocks are removed (app.services.retention).
"""

from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Integer, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class RetentionSetting(Base):
    __tablename__ = "retention_settings"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('ask_conversations', 'audit_ledger')", name="ck_retention_settings_kind"
        ),
        CheckConstraint("days IN (7, 30, 90, 180, 365)", name="ck_retention_settings_days"),
    )

    kind: Mapped[str] = mapped_column(String(32), primary_key=True)
    days: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_by: Mapped[str] = mapped_column(String(254), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # The last daily run, and what it removed.
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_removed: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)


class AuditCheckpoint(Base):
    """The last block removed by a retention run: the remaining ledger must follow it."""

    __tablename__ = "audit_checkpoints"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    sequence_number: Mapped[int] = mapped_column(BigInteger, nullable=False)
    block_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    blocks_removed: Mapped[int] = mapped_column(Integer, nullable=False)
    # Blocks written before this were removed.
    removed_before: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
