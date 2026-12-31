import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String, Text, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

# What a person judged: the diagnosis, the fix (a code change's diff) or the code review.
FEEDBACK_SUBJECTS = ("diagnosis", "fix", "code_review")
FEEDBACK_THUMBS = ("up", "down")


class AiFeedback(Base):
    """A thumbs up or down, with an optional one-line reason, on something an agent produced.

    `agent_key` is the agent that produced it, so the Accuracy view can add them up per agent.
    `ref` names the exact thing judged (a diagnosis version, a pull request number), when there
    is one. A person can change their mind: the latest row per person and subject counts.
    """

    __tablename__ = "ai_feedback"
    __table_args__ = (
        CheckConstraint(
            f"subject IN ({', '.join(repr(s) for s in FEEDBACK_SUBJECTS)})",
            name="ck_ai_feedback_subject",
        ),
        CheckConstraint(
            f"verdict IN ({', '.join(repr(v) for v in FEEDBACK_THUMBS)})",
            name="ck_ai_feedback_verdict",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    incident_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("incidents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    subject: Mapped[str] = mapped_column(String(16), nullable=False)
    agent_key: Mapped[str] = mapped_column(String(32), nullable=False)
    ref: Mapped[str | None] = mapped_column(String(64), nullable=True)
    verdict: Mapped[str] = mapped_column(String(4), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    given_by: Mapped[str] = mapped_column(String(128), nullable=False)
    given_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )
