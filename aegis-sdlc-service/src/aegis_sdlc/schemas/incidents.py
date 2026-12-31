"""Request and response models for the incident ledgers."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from aegis_sdlc.core.domain import StepKind
from aegis_sdlc.core.json_types import JsonValue

Person = Annotated[str, Field(min_length=1, max_length=200)]


class AuditEntryResponse(BaseModel):
    """One audit-ledger (step-log) entry of an incident, with its hash links."""

    id: int
    work_item_id: str | None
    stage: str
    round: int
    kind: StepKind
    input: dict[str, JsonValue]
    rationale: str
    decision: str
    output: dict[str, JsonValue]
    at: datetime
    prev_hash: str
    hash: str


class AuditLedgerPage(BaseModel):
    """A page of the audit ledger, oldest first; `next_cursor` is null on the last page."""

    entries: list[AuditEntryResponse]
    next_cursor: int | None


class SubLedgerResponse(BaseModel):
    """The consolidated record of an incident."""

    incident_key: str
    status: Literal["open", "resolved", "closed", "reopened", "failed"]
    data: dict[str, JsonValue]
    updated_at: datetime


class ClosureRequest(BaseModel):
    """Close an incident or reopen a closed one."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["closed", "reopened"]
    by: Person
    note: Annotated[str, Field(max_length=2000)] | None = None
