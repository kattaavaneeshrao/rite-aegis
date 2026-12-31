"""`FaultSuggestion`: a known fault drafted from an unknown fault that was fixed.

When an unknown fault (U01) is fixed and the fix is confirmed (its fix record approved, or the
7-day watch of its code fix closed with no recurrence), Aegis drafts a known fault from it: a
rule's values (name, component, tier, priority, fix, log pattern) filled in from the incident.
A person approves or rejects the draft under Catalog, Suggested faults. Approving opens the
rule form with the values filled in; saving that form adds the rule, and the suggestion is
`adopted` with the rule's code. Nothing becomes a rule without a person.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin

SUGGESTION_STATUSES = ("pending", "approved", "rejected", "adopted")
# What confirmed the fix: an approved fix record (an action fixed it), or the 7-day watch of a
# merged code fix.
SUGGESTION_SOURCES = ("fix_record", "watch")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class FaultSuggestion(Base, TimestampMixin):
    __tablename__ = "fault_suggestions"
    __table_args__ = (
        CheckConstraint(_in("status", SUGGESTION_STATUSES), name="ck_fault_suggestions_status"),
        CheckConstraint(_in("source", SUGGESTION_SOURCES), name="ck_fault_suggestions_source"),
        CheckConstraint(
            "status = 'pending' OR (decided_by IS NOT NULL AND decided_at IS NOT NULL)",
            name="ck_fault_suggestions_decided",
        ),
        Index("ix_fault_suggestions_product_status", "product", "status", "drafted_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # One suggestion per incident: the second confirmation of the same fix finds the first.
    incident_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("incidents.id", ondelete="CASCADE"),
        unique=True,
        nullable=False,
    )
    product_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    product: Mapped[str] = mapped_column(String(64), nullable=False)
    environment: Mapped[str] = mapped_column(String(32), nullable=False)
    incident_ref: Mapped[str] = mapped_column(String(64), nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    # The code the rule would take (the application's next free F code when drafted).
    code: Mapped[str] = mapped_column(String(8), nullable=False)
    # The rule's values, as the Catalog's rule form takes them (RuleWrite without the reason).
    draft: Mapped[dict[str, Any]] = mapped_column(JSONB(), nullable=False)
    # What the draft was made from, for the person deciding.
    cause: Mapped[str] = mapped_column(Text, nullable=False, default="")
    resolution: Mapped[str] = mapped_column(Text, nullable=False, default="")
    sample_lines: Mapped[list[str]] = mapped_column(JSONB(), nullable=False, default=list)
    drafted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    decided_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # The rule an approved suggestion became, once its form was saved.
    rule_code: Mapped[str | None] = mapped_column(String(8), nullable=True)
    adopted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
