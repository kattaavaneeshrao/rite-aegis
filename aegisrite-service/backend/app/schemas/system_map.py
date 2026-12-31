"""The System Map API's shapes (system-map-design.md). Secrets never appear: only whether each
is set, its last characters, and whether the draft changed it."""

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from app.integrations.document import MapDocument
from app.schemas.common import Reason


class SecretRead(BaseModel):
    set: bool
    hint: str
    pending: bool


class ComponentRead(BaseModel):
    id: str
    type: str
    name: str
    x: int
    y: int
    values: dict[str, Any]
    secrets: dict[str, SecretRead]


class LinkRead(BaseModel):
    id: str
    a: str
    b: str
    label: str


class ReadinessRead(BaseModel):
    need: str
    label: str
    without: str
    given_by: list[str]


class TestRead(BaseModel):
    __test__ = False  # not a pytest test class

    ok: bool
    detail: str
    latency_ms: int
    at: datetime
    # False once the component was changed after the test: it has to be run again.
    counts: bool


class CheckRead(BaseModel):
    changed: bool
    missing: list[str]
    addresses: list[str]
    test_needed: bool
    blockers: list[str]


class DraftComponentRead(ComponentRead):
    check: CheckRead
    test: TestRead | None


class DraftInfo(BaseModel):
    updated_by: str
    updated_at: datetime


class LiveComponentRead(ComponentRead):
    # connected, degraded, down or not_monitored (never "healthy" without a signal).
    status: str
    reasons: list[str]
    incident_ids: list[str]


class LiveLinkRead(LinkRead):
    status: str


class MapRead(BaseModel):
    product: str
    environment: str
    # None until the environment's first save.
    version: int | None
    saved_by: str | None
    saved_at: datetime | None
    reason: str | None
    components: list[LiveComponentRead]
    links: list[LiveLinkRead]
    readiness: list[ReadinessRead]
    # Log names seen in the last day that no box lists: lines Aegis reads but can't place.
    unmapped_log_components: list[str] = Field(default_factory=list)
    draft: DraftInfo | None


class DraftRead(BaseModel):
    product: str
    environment: str
    base_version: int
    revision: int
    updated_by: str
    updated_at: datetime
    components: list[DraftComponentRead]
    links: list[LinkRead]
    # Empty when Save may go ahead.
    blockers: list[str]
    changes: list[str]
    readiness: list[ReadinessRead]
    # Someone saved the map since this draft began: it can't be saved any more.
    stale: bool


class VersionRead(BaseModel):
    number: int
    saved_by: str
    saved_at: datetime
    reason: str
    components: int
    links: int


class StartDraftIn(BaseModel):
    # Start from this saved version (to roll back); the latest when left out.
    from_version: int | None = Field(default=None, ge=1)


class DraftWrite(BaseModel):
    revision: int = Field(ge=1)
    document: MapDocument


class SecretWrite(BaseModel):
    value: str = Field(min_length=1, max_length=20000)


class SaveIn(BaseModel):
    reason: Reason


class ComponentTypesRead(BaseModel):
    types: list[dict[str, Any]]
    needs: list[dict[str, str]]


class TestOutcome(BaseModel):
    __test__ = False

    test: TestRead
    draft: DraftRead
