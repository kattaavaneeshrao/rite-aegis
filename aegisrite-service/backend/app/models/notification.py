"""`NotificationDelivery`: one message to one Teams or Email box about one timeline event.

The notifications poller (app.notifications.poller) inserts the row before it sends, and the
unique key (event, channel, box) means a message goes out once even when two passes overlap.
`next_attempt_at` is both the retry time of a failed send and the lease on a send in progress.
"""

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

DELIVERY_STATUSES = ("sent", "failed", "gave_up")
DELIVERY_KINDS = (
    "opened",
    "approval_requested",
    "approval_escalated",
    "approval_expired",
    "closed",
    # Aegis v2 B4: Planning says the fix is a code change, which people make.
    "code_fix_needed",
    # Aegis v2 B6: Verify found the fix did not work (and retries, or gives up); a fix record
    # waits for a person to approve it into the knowledge base.
    "verify_failed",
    "fix_record_pending",
    # Aegis v2 B7: Oversight's review of a decision came out serious.
    "oversight_serious",
    # Aegis v2 Phase 6: the coding agent needs an answer, a pull request is ready for review, or
    # the code fix did not complete.
    "code_fix_question",
    "code_fix_review",
    "code_fix_failed",
)
DELIVERY_CHANNELS = ("teams", "email")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(value) for value in values)})"


class NotificationDelivery(Base):
    __tablename__ = "notification_deliveries"
    __table_args__ = (
        UniqueConstraint(
            "event_id", "channel", "box_id", name="uq_notification_deliveries_event_channel_box"
        ),
        CheckConstraint(_in("status", DELIVERY_STATUSES), name="ck_notification_deliveries_status"),
        CheckConstraint(
            _in("channel", DELIVERY_CHANNELS), name="ck_notification_deliveries_channel"
        ),
        Index(
            "ix_notification_deliveries_retry",
            "next_attempt_at",
            postgresql_where="status = 'failed'",
        ),
        Index("ix_notification_deliveries_incident", "incident_id", "box_id"),
        Index("ix_notification_deliveries_created_at", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # The timeline event (incident_events.id) the message is about; for `oversight_serious`, the
    # review's id (oversight_reviews.id).
    event_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # Null for a message about a decision that has no incident (an Oversight review of a dismissal).
    incident_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    product: Mapped[str] = mapped_column(String(64), nullable=False)
    environment: Mapped[str] = mapped_column(String(32), nullable=False)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    channel: Mapped[str] = mapped_column(String(8), nullable=False)
    # The System Map component id of the Teams or Email box.
    box_id: Mapped[str] = mapped_column(String(40), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Why the last attempt failed, in a sentence: never a secret or the webhook address.
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
