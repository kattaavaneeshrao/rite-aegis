"""What the console's System Health page reads (console plan C2 to C5, C7)."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.common import Reason


class LogLineRead(BaseModel):
    """One recent, redacted log line."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    time: datetime
    level: str | None
    component: str
    entity: str | None
    request_id: str | None
    text: str


class LogLinesRead(BaseModel):
    lines: list[LogLineRead]
    # Pass back as `after_id` to get only newer lines; null when there are none yet.
    next_after_id: str | None
    # Pass back as `before_id` for the page of older lines; null when this page reached the start.
    older_before_id: str | None = None
    # On the first page of a time range (`since`/`until`): how many lines the whole range holds,
    # with the same filters. Null for the live tail and for older pages.
    total: int | None = None
    # How many hours of lines Aegis keeps (SIGNAL_LINES_RETENTION_HOURS): no range reaches further.
    kept_hours: int


class PatternRead(BaseModel):
    """A warn/error log template seen in the last 24 hours, against its normal."""

    model_config = ConfigDict(from_attributes=True)

    template_id: str
    component: str
    template: str
    status: Literal["NEW", "UP", "SAME"]
    last_hour: int
    last_24h: int
    # Lines on a normal day (the 6 days before); null until there is history to compare with.
    normal_24h: float | None
    first_seen: datetime
    last_seen: datetime
    # A person decided it is noise: still counted, never an incident until unmuted.
    muted: bool = False


class TableFreshnessRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    entity: str
    status: Literal["waiting", "on_time", "late", "overdue"]
    last_load_at: datetime | None
    every_minutes: int
    grace_minutes: int
    late_minutes: int | None


class FreshnessRead(BaseModel):
    # False when the product's pack lists no scheduled tables (freshness.yaml): the page says
    # so instead of looking empty.
    configured: bool
    tables: list[TableFreshnessRead]


class ServiceRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    name: str
    kind: Literal["log_source", "component"]
    state: Literal[
        "up", "starting", "degraded", "down", "unknown", "logging", "errors", "silent", "quiet"
    ]
    detail: str
    last_seen_at: datetime | None


class DatabaseSeriesPoint(BaseModel):
    at: datetime
    response_ms: int | None
    sessions_pct: float | None
    ok: bool


class DatabaseRead(BaseModel):
    """A database box on the saved System Map and how it has been answering (database
    monitoring). `deep`: it is signed in to and timed; otherwise only its port is checked."""

    id: str
    name: str
    engine: str
    deep: bool
    status: Literal["ok", "slow", "pool_high", "down", "waiting"]
    last_at: datetime | None
    connect_ms: int | None
    query_ms: int | None
    response_ms: int | None
    usual_ms: int | None
    ratio: float | None
    sessions_used: int | None
    sessions_max: int | None
    sessions_pct: float | None
    # The sessions of the login Aegis signs in with, among the server's (all users) above.
    own_sessions: int | None = None
    detail: str | None
    # Set on a deep box whose latest answering sample could not read the connections: what to
    # grant its user. None otherwise.
    sessions_note: str | None = None
    # The last 120 samples, oldest first.
    series: list[DatabaseSeriesPoint]


class ProbeRead(BaseModel):
    """A System Map component Aegis probes (story M-07), with its last probe."""

    id: str
    name: str
    kind: str  # the component's type: frontend, backend, application_service, ...
    # Scheme, host and path of what is asked; never a query or credentials.
    address: str
    status: Literal["up", "down", "not_checked"]
    checked_at: datetime | None
    response_ms: int | None
    detail: str | None
    failures: int
    failures_before_incident: int
    interval_seconds: int
    incident_id: str | None


class PatternMuteIn(BaseModel):
    """Mute or unmute one error pattern of a product environment, with why (audited)."""

    product: str = Field(pattern=r"^[A-Z][A-Z0-9_]{0,31}$")
    environment: str = Field(pattern=r"^[A-Z][A-Z0-9_]{0,31}$")
    component: str = Field(min_length=1, max_length=128)
    template_id: str = Field(pattern=r"^[0-9a-f]{16}$")
    reason: Reason


class PatternMutedRead(BaseModel):
    component: str
    template_id: str
    template: str
    muted: bool
