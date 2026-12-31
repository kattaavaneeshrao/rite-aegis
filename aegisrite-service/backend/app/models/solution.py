import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

# agent: the solution step drafted it; catalog: the fault's catalog workaround, when the model
# is unavailable (G27); unavailable: neither.
SOLUTION_SOURCES = ("agent", "catalog", "unavailable")


class IncidentSolution(Base):
    """One draft of an incident's suggested solution (story 22, decision G24).

    Every draft is kept, the latest not rejected is the one shown, so a rejected or replaced
    draft stays auditable and feedback can name the exact draft.
    """

    __tablename__ = "incident_solutions"
    __table_args__ = (
        UniqueConstraint("incident_id", "version", name="uq_incident_solutions_version"),
        CheckConstraint(
            f"source IN ({', '.join(repr(s) for s in SOLUTION_SOURCES)})",
            name="ck_incident_solutions_source",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    incident_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("incidents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    cause: Mapped[str] = mapped_column(Text, nullable=False)
    steps: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    risks: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Each cited passage: its citation id, kind, reference and title, as retrieved.
    citations: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    # The actions it recommends, in order, with their parameters: always the fault's own plan
    # or a subset of what its tier allows (G26).
    recommended_plan: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    # Each check of G26: {"check", "ok", "detail"}.
    validation: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    thin_evidence: Mapped[bool] = mapped_column(Boolean, nullable=False)
    # Failed validation twice: kept for the audit, never shown (AC8).
    rejected: Mapped[bool] = mapped_column(Boolean, nullable=False)
    # Why the AI explanation is missing, when it is (G27), or what was found thin.
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The graph's path: straight (known fault with knowledge) or investigate (G21).
    path: Mapped[str] = mapped_column(String(16), nullable=False)
    # On the investigation path (story 23): the timeline, likely causes with their lines, and
    # the tool steps taken. Null on the straight path.
    investigation: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    # Aegis v2 B3: what the incident touches, worked out by code (no model): the affected boxes
    # of the System Map, the related open incidents and a suggested merge. Null on drafts from
    # before B3.
    scope: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    # Planning went ahead before this was ready (the diagnose budget ran out).
    diagnose_timed_out: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


FEEDBACK_VERDICTS = ("accept", "edit", "reject")


class SolutionFeedback(Base):
    """A person's Accept, Edit or Reject on one solution version (story 26, decision G32).

    An edit keeps the person's text beside the draft. `expected_plan` is what it should have
    recommended, when they say; exported to the solution evaluation set.
    """

    __tablename__ = "solution_feedback"
    __table_args__ = (
        CheckConstraint(
            f"verdict IN ({', '.join(repr(v) for v in FEEDBACK_VERDICTS)})",
            name="ck_solution_feedback_verdict",
        ),
        CheckConstraint(
            "verdict <> 'edit' OR coalesce(length(trim(edited_text)), 0) > 0",
            name="ck_solution_feedback_edit_text",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    solution_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("incident_solutions.id", ondelete="CASCADE"), nullable=False
    )
    incident_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("incidents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    verdict: Mapped[str] = mapped_column(String(8), nullable=False)
    edited_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    expected_plan: Mapped[list[str] | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    given_by: Mapped[str] = mapped_column(String(128), nullable=False)
    given_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class SolutionMessage(Base):
    """One message of talking an incident's solution through with the agent (story 27a, G36).

    The person's text is redacted before it is stored. The agent's message keeps the read-only
    tool steps it took (names and digests). `solution_version` is the version the conversation
    led to, so the person's inputs stay with the version they shaped.
    """

    __tablename__ = "solution_messages"
    __table_args__ = (
        UniqueConstraint("incident_id", "seq", name="uq_solution_messages_seq"),
        CheckConstraint("role IN ('person', 'agent')", name="ck_solution_messages_role"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    incident_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("incidents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    role: Mapped[str] = mapped_column(String(8), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    tool_calls: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, server_default="[]", default=list
    )
    solution_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    given_by: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
