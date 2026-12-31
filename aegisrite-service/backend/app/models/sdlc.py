"""The code-fix hand-off to the SDLC Service (Aegis v2, Phase 6).

- `SdlcWorkItem`: one approved code fix. Created in the same transaction as the person's approval
  (so the audit ledger and this row agree), sent to the SDLC Service with its `idempotency_key`
  (`SUBMITTING`, retried with a doubling delay), then moved by the service's signed events.
  `status` is the service's own status where an event tells us one, plus `SUBMITTING` and
  `SUBMIT_FAILED`, which only Aegis knows. At most one work item per incident is active.
- `SdlcEvent`: every event the service delivered, once (`event_id` is the primary key, so a
  redelivery is recognised), and what was done with it. `signal_state` records the one thing that
  must not be lost: telling the incident's workflow that the pull request was merged, or that the
  work ended without one.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin

# `SUBMITTING` and `SUBMIT_FAILED` are Aegis's; the rest are the service's WorkItemStatus values
# an event can tell us about (contracts/sdlc-service.v1.yaml).
SUBMITTING = "SUBMITTING"
SUBMIT_FAILED = "SUBMIT_FAILED"
RECEIVED = "RECEIVED"
ACCEPTED = "ACCEPTED"
REJECTED = "REJECTED"
NEEDS_INFO = "NEEDS_INFO"
CODING = "CODING"
PR_OPEN = "PR_OPEN"
DONE = "DONE"
MERGED = "MERGED"
PRE_QA = "PRE_QA"
ENVIRONMENT_ISSUE = "ENVIRONMENT_ISSUE"
NOT_REPRODUCIBLE = "NOT_REPRODUCIBLE"
DEPLOYING = "DEPLOYING"
POST_QA = "POST_QA"
RESOLVED = "RESOLVED"
CLOSED = "CLOSED"
FAILED = "FAILED"
CANCELLED = "CANCELLED"

# SDLC v5: MERGED is no longer final (the service goes on to deploy and verify the fix);
# RESOLVED is final from the service's side. ENVIRONMENT_ISSUE waits for a person.
ACTIVE_STATUSES = (
    SUBMITTING,
    RECEIVED,
    ACCEPTED,
    PRE_QA,
    ENVIRONMENT_ISSUE,
    NEEDS_INFO,
    CODING,
    PR_OPEN,
    DONE,
    MERGED,
    DEPLOYING,
    POST_QA,
)
TERMINAL_STATUSES = (SUBMIT_FAILED, REJECTED, NOT_REPRODUCIBLE, RESOLVED, CLOSED, FAILED, CANCELLED)
# A pull request that was merged, however far the service has taken it since.
MERGED_STATUSES = (MERGED, DEPLOYING, POST_QA, RESOLVED)
WORK_ITEM_STATUSES = (*ACTIVE_STATUSES, *TERMINAL_STATUSES)
# The service's rework budget (contracts: "at most 3 rounds").
MAX_ROUNDS = 3

EVENT_OUTCOMES = ("applied", "stale", "ignored")
SIGNAL_STATES = ("none", "pending", "sent")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(value) for value in values)})"


class SdlcWorkItem(Base, TimestampMixin):
    __tablename__ = "sdlc_work_items"
    __table_args__ = (
        CheckConstraint(_in("status", WORK_ITEM_STATUSES), name="ck_sdlc_work_items_status"),
        CheckConstraint(f"round >= 1 AND round <= {MAX_ROUNDS}", name="ck_sdlc_work_items_round"),
        CheckConstraint("attempts >= 0", name="ck_sdlc_work_items_attempts"),
        # One active work item per incident, even under concurrent approvals.
        Index(
            "uq_sdlc_work_items_active_incident",
            "incident_id",
            unique=True,
            postgresql_where=text(_in("status", ACTIVE_STATUSES)),
        ),
        Index("ix_sdlc_work_items_incident", "incident_id", "created_at"),
        Index(
            "ix_sdlc_work_items_due",
            "next_attempt_at",
            postgresql_where=text("status = 'SUBMITTING'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    incident_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("incidents.id", ondelete="RESTRICT"), nullable=False
    )
    # The code-fix approval: its id is in the audit ledger block and in the request, and the
    # service asks `GET /api/v1/sdlc/approvals/{approval_id}` before it accepts the work item.
    approval_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), unique=True, nullable=False)
    # The service's id for the work item; known once it answered (or sent its first event).
    work_item_id: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default=SUBMITTING)
    # The coding round (1 to 3), from the service's `rework` events.
    round: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    not_reproduced: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    not_reproduced_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The pull request (the contract calls it `pr_url`; the console's tab says merge request).
    mr_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The last event applied: its ULID (they sort by time) and how many were applied.
    last_event_id: Mapped[str | None] = mapped_column(String(26), nullable=True)
    last_event_seq: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    approver: Mapped[str] = mapped_column(String(128), nullable=False)
    requester: Mapped[str] = mapped_column(String(128), nullable=False)
    approval_reason: Mapped[str] = mapped_column(String(500), nullable=False)
    repository: Mapped[str] = mapped_column(String(140), nullable=False)
    base_branch: Mapped[str] = mapped_column(String(255), nullable=False)
    # The exact request, so every retry sends the same body (the idempotency key needs that).
    request: Mapped[dict[str, Any]] = mapped_column(JSONB(), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Why the last send failed, in a sentence: never a token or a response body.
    last_error: Mapped[str | None] = mapped_column(String(300), nullable=True)
    # How it ended, from the service (`failed.reason`, `rejected.reason`) and its detail.
    end_reason: Mapped[str | None] = mapped_column(String(48), nullable=True)
    end_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The question the service waits on: {id, question, stage, asked_at}.
    open_question: Mapped[dict[str, Any] | None] = mapped_column(JSONB(), nullable=True)
    # The change summary of `done` and `merged` (plan, test files, what changed, files).
    summary: Mapped[dict[str, Any] | None] = mapped_column(JSONB(), nullable=True)
    # The pull request that reverts the merged fix, once a person asked for it (the service
    # opens it on the code host and never merges it).
    revert_pr_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    revert_pr_number: Mapped[int | None] = mapped_column(Integer, nullable=True)


class SdlcEvent(Base):
    __tablename__ = "sdlc_events"
    __table_args__ = (
        CheckConstraint(_in("outcome", EVENT_OUTCOMES), name="ck_sdlc_events_outcome"),
        CheckConstraint(_in("signal_state", SIGNAL_STATES), name="ck_sdlc_events_signal_state"),
        Index("ix_sdlc_events_item", "sdlc_work_item_id", "event_id"),
        Index(
            "ix_sdlc_events_signal",
            "signal_state",
            postgresql_where=text("signal_state = 'pending'"),
        ),
    )

    # The service's ULID: the token's `jti` too, so a retried delivery is this same row.
    event_id: Mapped[str] = mapped_column(String(26), primary_key=True)
    sdlc_work_item_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sdlc_work_items.id", ondelete="RESTRICT"), nullable=False
    )
    type: Mapped[str] = mapped_column(String(24), nullable=False)
    round: Mapped[int] = mapped_column(Integer, nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB(), nullable=False)
    outcome: Mapped[str] = mapped_column(String(8), nullable=False)
    # For `stale` and `ignored`: why it changed nothing.
    outcome_detail: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # `pending` until the incident's workflow has been told (merged, closed, failed); then `sent`.
    signal_state: Mapped[str] = mapped_column(String(8), nullable=False, default="none")


# SDLC v5: Oversight's watch after a resolved fix. `watching` until the watch ends; then `closed`
# (no recurrence: the incident is closed), `reopened` (the error came back, a person approves a
# new fix) or `flagged` (it came back after an earlier reopen: a person must look into it).
WATCHING = "watching"
WATCH_CLOSED = "closed"
WATCH_REOPENED = "reopened"
WATCH_FLAGGED = "flagged"
WATCH_STATUSES = (WATCHING, WATCH_CLOSED, WATCH_REOPENED, WATCH_FLAGGED)


class SdlcWatch(Base, TimestampMixin):
    """One 7-day watch of a resolved code fix (one per work item)."""

    __tablename__ = "sdlc_watches"
    __table_args__ = (
        CheckConstraint(_in("status", WATCH_STATUSES), name="ck_sdlc_watches_status"),
        Index("ix_sdlc_watches_incident", "incident_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    incident_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("incidents.id", ondelete="RESTRICT"), nullable=False
    )
    sdlc_work_item_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sdlc_work_items.id", ondelete="RESTRICT"),
        unique=True,
        nullable=False,
    )
    # The Temporal workflow that watches (`oversight-watch-<work item id>`).
    workflow_id: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=WATCHING)
    # What `resolved` said: the error to look for, the merge, when it was deployed, the evidence.
    error_signature: Mapped[str | None] = mapped_column(String(500), nullable=True)
    merge_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    pr_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    deployed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    evidence: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    watch_until: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    check_every_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    checks_done: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # The last check: {recurred, summary, ...evidence}.
    last_check: Mapped[dict[str, Any] | None] = mapped_column(JSONB(), nullable=True)
    # Watches of this incident that ended in a reopen or a flag before this one.
    earlier_reopens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # The knowledge entry written at the close, and the SDLC ledger's closure call.
    kb_written_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ledger_notified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Why the last knowledge or ledger call failed (cleared when it succeeds).
    last_error: Mapped[str | None] = mapped_column(String(300), nullable=True)
