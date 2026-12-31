import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Computed,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
)
from sqlalchemy.dialects.postgresql import ARRAY, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin

RESOLUTION_TYPES = ("none", "action", "code_fix", "manual")
REVIEW_STATUSES = ("needs_review", "categorised", "not_required")
# Decision D5: how people categorise a closed incident where nothing ran.
CATEGORIES = ("false_positive", "self_cleared", "fixed_manually", "duplicate", "not_actionable")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(value) for value in values)})"


class FixHistory(Base, TimestampMixin):
    """The resolution record every closed incident gets (BR-COD-12, decision D5).

    Only verified records and records a person marked as fixed by hand are eligible to
    become fix knowledge (Architecture 4.5).
    """

    __tablename__ = "fix_history"
    __table_args__ = (
        CheckConstraint(_in("resolution_type", RESOLUTION_TYPES), name="ck_fix_history_type"),
        CheckConstraint(_in("review_status", REVIEW_STATUSES), name="ck_fix_history_review"),
        CheckConstraint(
            f"category IS NULL OR {_in('category', CATEGORIES)}", name="ck_fix_history_category"
        ),
        CheckConstraint(
            "category IS DISTINCT FROM 'fixed_manually' "
            "OR coalesce(length(trim(category_note)), 0) > 0",
            name="ck_fix_history_manual_note",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    incident_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("incidents.id", ondelete="RESTRICT"),
        unique=True,
        nullable=False,
    )
    product: Mapped[str] = mapped_column(String(64), nullable=False)
    environment: Mapped[str] = mapped_column(String(32), nullable=False)
    rule_code: Mapped[str] = mapped_column(String(32), nullable=False)
    entity: Mapped[str] = mapped_column(String(128), nullable=False)
    component: Mapped[str | None] = mapped_column(String(64), nullable=True)
    log_template: Mapped[str | None] = mapped_column(Text, nullable=True)
    root_cause: Mapped[str | None] = mapped_column(Text, nullable=True)
    resolution_type: Mapped[str] = mapped_column(String(16), nullable=False)
    # The action that ran, or in Shadow the action that would have run.
    action_code: Mapped[str | None] = mapped_column(String(16), nullable=True)
    outcome: Mapped[str] = mapped_column(String(32), nullable=False)
    verified: Mapped[bool] = mapped_column(Boolean, nullable=False)
    shadow: Mapped[bool] = mapped_column(Boolean, nullable=False)
    close_reason: Mapped[str] = mapped_column(String(32), nullable=False)
    review_status: Mapped[str] = mapped_column(String(16), nullable=False)
    category: Mapped[str | None] = mapped_column(String(32), nullable=True)
    category_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    categorised_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    categorised_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    knowledge_eligible: Mapped[bool] = mapped_column(
        Boolean,
        Computed("verified OR coalesce(category = 'fixed_manually', false)", persisted=True),
    )
    ticket: Mapped[str | None] = mapped_column(String(64), nullable=True)
    mr_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    files_changed: Mapped[list[str] | None] = mapped_column(ARRAY(Text), nullable=True)
    reviewer: Mapped[str | None] = mapped_column(String(128), nullable=True)
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    closed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    time_to_close_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
