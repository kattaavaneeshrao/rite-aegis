"""What the API says about Verify (Aegis v2 B6): an incident's verification and the fix records."""

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict

from app.schemas.common import Reason

VerificationState = Literal["pending", "checking", "verified", "failed", "not_started"]
CheckKindRead = Literal["rule_quiet", "probe", "database"]
CheckStatusRead = Literal["ok", "failed", "not_applicable", "pending"]
NextStep = Literal["resolved", "retry_diagnose", "waiting_for_people"]


class VerificationCheckRead(BaseModel):
    name: str
    kind: CheckKindRead
    status: CheckStatusRead
    detail: str


class VerificationRead(BaseModel):
    """The incident's latest verification. `state` is `checking` from the moment the window opens
    until Verify has judged (the window and the checks), then `verified` or `failed`. A
    verification cut short by a close or a person taking the incident over reads `failed` with
    `next` null."""

    state: VerificationState
    attempt: int
    window_seconds: int
    started_at: datetime | None
    ends_at: datetime | None
    finished_at: datetime | None
    checks: list[VerificationCheckRead]
    next: NextStep | None


class FixRecordRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    incident_id: uuid.UUID
    incident_ref: str
    product: str
    environment: str
    title: str
    root_cause: str
    resolution: str
    resolution_type: Literal["action", "manual"]
    verification_outcome: Literal["verified"]
    actions: list[str]
    drafted_by: Literal["verify", "fallback"]
    drafted_at: datetime
    status: Literal["pending", "approved", "rejected"]
    decided_by: str | None
    decided_at: datetime | None
    decision_reason: str | None
    kb_pushed: bool
    # Beyond the agreed shape (additive): the evidence in a sentence or two, and for a fallback
    # draft why the model did not write it.
    evidence_summary: str = ""
    drafted_note: str | None = None


class FixRecordDecisionIn(BaseModel):
    """Approving or rejecting a fix record needs a reason of 3 to 500 characters."""

    reason: Reason
