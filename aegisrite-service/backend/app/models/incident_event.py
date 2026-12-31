import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

EVENT_TYPES = (
    "DETECTED",
    "DETECTION_GROUPED",
    "DECISION_RECORDED",
    "HELD",
    "RELEASED",
    "CLOSED",
    "RESOLUTION_RECORDED",
    "RESOLUTION_CATEGORISED",
    # Phase 2: approval and execution.
    "APPROVAL_REQUESTED",
    "APPROVAL_DECIDED",
    "APPROVAL_ESCALATED",
    "APPROVAL_EXPIRED",
    "APPROVAL_CANCELLED",
    "ACTION_STARTED",
    "ACTION_SUCCEEDED",
    "ACTION_FAILED",
    "ACTION_REFUSED",
    "RESOLVED",
    # Phase 3 (story 11): a Suspected incident confirmed by a person.
    "CONFIRMED",
    # Phase 3 (story 22): the suggested solution, shown or rejected (G24, G26).
    "SOLUTION_PROPOSED",
    "SOLUTION_REJECTED",
    # Routed to its component's owner; a person asked for a solution's plan (migration 0024).
    "INCIDENT_ROUTED",
    "PLAN_REQUESTED",
    # Story 29 (G31): a person took it on to do by hand.
    "MANUAL_TAKEN",
    # Aegis v2 B3: Diagnose runs first on every incident; Planning waits for it, up to a budget.
    "DIAGNOSE_STARTED",
    "DIAGNOSE_COMPLETED",
    "DIAGNOSE_TIMED_OUT",
    # Aegis v2 B4: Planning's answers and the rounds a person's rejection asks for.
    "PLAN_PROPOSED",
    "CODE_CHANGE_NEEDED",
    "NO_PLAN",
    "REPLAN_REQUESTED",
    "PLANNING_ROUNDS_EXHAUSTED",
    # Aegis v2 B6: Verify's re-check after the product reported success, and the fix record.
    "VERIFY_STARTED",
    "VERIFY_PASSED",
    "VERIFY_FAILED",
    "VERIFY_RETRY",
    "VERIFY_GAVE_UP",
    "FIX_RECORD_DRAFTED",
    "FIX_RECORD_APPROVED",
    "FIX_RECORD_REJECTED",
    # A known fault drafted from a fixed unknown fault, and an Admin's decision on it.
    "FAULT_SUGGESTED",
    "FAULT_SUGGESTION_APPROVED",
    "FAULT_SUGGESTION_REJECTED",
    "FAULT_SUGGESTION_ADOPTED",
    # Aegis v2 Phase 6: the code fix hand-off to the SDLC Service. People approve or reject the
    # code change; the service's signed events (accepted, refused, a question, not reproduced,
    # the pull request, ready for review, rework, merged, closed, failed) are on the timeline.
    "CODE_FIX_APPROVED",
    "CODE_FIX_REJECTED",
    "CODE_FIX_SUBMITTED",
    "CODE_FIX_SUBMIT_FAILED",
    "CODE_FIX_ACCEPTED",
    "CODE_FIX_REFUSED",
    "CODE_FIX_QUESTION",
    "CODE_FIX_ANSWERED",
    "CODE_FIX_NOT_REPRODUCED",
    "CODE_FIX_PR_OPENED",
    "CODE_FIX_READY",
    "CODE_FIX_REWORK",
    "CODE_FIX_CHANGES_REQUESTED",
    "CODE_FIX_CANCEL_REQUESTED",
    "CODE_FIX_MERGED",
    "CODE_FIX_CLOSED",
    "CODE_FIX_ENVIRONMENT_ISSUE",
    "CODE_FIX_ENVIRONMENT_RESOLVED",
    # a person asked to revert the merged fix, and the revert pull request is open
    "CODE_FIX_REVERT_REQUESTED",
    "CODE_FIX_REVERT_OPENED",
    "CODE_FIX_DEPLOYED",
    "CODE_FIX_POST_QA_FAILED",
    "CODE_FIX_RESOLVED",
    "CODE_FIX_FAILED",
    # SDLC v5: Oversight's watch after a resolved fix: started, closed (the error stayed away),
    # reopened (it came back) or flagged for a person (it came back after one reopen).
    "OVERSIGHT_WATCH_STARTED",
    "OVERSIGHT_WATCH_CLOSED",
    "OVERSIGHT_WATCH_REOPENED",
    "OVERSIGHT_WATCH_FLAGGED",
)


class IncidentEvent(Base):
    """One entry on an incident's timeline (BR-INC-03). Append-only."""

    __tablename__ = "incident_events"
    __table_args__ = (
        UniqueConstraint("incident_id", "seq", name="uq_incident_events_incident_seq"),
        CheckConstraint(
            f"type IN ({', '.join(repr(value) for value in EVENT_TYPES)})",
            name="ck_incident_events_type",
        ),
        CheckConstraint("actor_type IN ('user', 'system')", name="ck_incident_events_actor_type"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    incident_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("incidents.id", ondelete="RESTRICT"), nullable=False
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    type: Mapped[str] = mapped_column(String(32), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    actor_type: Mapped[str] = mapped_column(String(16), nullable=False)
    # Detections carry their event id, so a redelivered event writes nothing.
    source_event_id: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True)
    data: Mapped[dict[str, Any]] = mapped_column(JSONB(), nullable=False, default=dict)
