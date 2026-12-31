"""Probes of the monitored components on each saved System Map (story M-07).

A frontend's address, a backend's or an application service's health URL, an external system's
status page, a database's, Kafka's or a file server's port: every monitored component with an
address is asked, every `probe_seconds`, whether it answers, with the same fixed request as its
Test connection (app.integrations.testers: the same address checks, timeouts and wording).

- Each result is written to `component_probes`, so the map's status shows it.
- After PROBE_FAILURES_BEFORE_INCIDENT failures in a row (default 1: the first failed probe), a
  candidate of kind `unreachable` goes to `candidates.<product>`; the fallback opens it at once as
  U01, HIGH, on that component, titled "<name> is down". While it keeps failing, it is raised
  again every ANOMALY_PERSIST_MINUTES (grouped into the same incident). Its evidence names the
  component as `map/<component id>`, which is how the map finds the incident again.
- When the component answers again, its open incident is closed by the signals service
  (app.signals.recovery): "<name> answers again (down for 4m 12s)", recovered on its own.

A database box with its read-only user is also timed (database monitoring): the sign-in, a
`SELECT 1` and its sessions against the limit are kept as `db_samples`. From them, the same
candidate path raises `db_slow` (the response several times its usual and well above it, probe
after probe) and `db_pool` (the sessions at the warning percent of the limit, probe after probe),
again every ANOMALY_PERSIST_MINUTES while it lasts, so they close like any probe incident once it
clears. The usual response is read from the samples (app.services.db_samples) by the signals
service and handed in with `set_usual`.

A component without an address has nothing to probe and is judged by its logs alone.

A PostgreSQL or Oracle box that answers is also asked, every SECURITY_SWEEP_MINUTES, what its
read-only user could change (story S-01), from the catalogue only; the security sweep reads the
answer from its probe row. Here, because this service is the one that reaches the databases.
"""

import asyncio
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from aegis_connector.events import deterministic_ulid
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.integrations.boxes import probe_component
from app.integrations.db_activity import DbActivity
from app.integrations.db_monitor import (
    DbThresholds,
    is_pool_high,
    is_slow,
    pool_text,
    ratio_of,
    sessions_pct,
    slow_text,
)
from app.integrations.deep_checks import DbSample
from app.integrations.testers import ConnectionResult, ConnectionTester
from app.integrations.types import TYPES, needs_connection_test
from app.models.db_sample import DbActivity as DbActivityRow
from app.models.system_map import ComponentProbe
from app.schemas.signals import Candidate, CandidateKind, EvidenceLine, anomaly_group_key
from app.services.app_settings import AppOverrides
from app.services.db_samples import add_sample, usual_by_component

DEFAULT_DB_THRESHOLDS = DbThresholds()
MAX_CONCURRENT_PROBES = 10
MIN_PROBE_SECONDS = 15


@dataclass(frozen=True)
class ProbeTarget:
    product: str
    environment: str
    environment_id: uuid.UUID
    component_id: str
    name: str
    type: str
    values: Mapping[str, Any] = field(compare=False)
    interval_seconds: int = 60
    # A database's or Kafka's read-only credentials, opened from the map (story M-10).
    secrets: Mapping[str, str] = field(default_factory=dict, compare=False, repr=False)

    @property
    def key(self) -> tuple[uuid.UUID, str]:
        return self.environment_id, self.component_id


def probe_targets(
    product: str,
    environment: str,
    environment_id: uuid.UUID,
    body: Mapping[str, Any],
    secrets: Mapping[str, Mapping[str, str]] | None = None,
) -> list[ProbeTarget]:
    """The saved map's monitored components that have an address to probe, each with its
    secrets (by component id) when it has any."""
    secrets = secrets or {}
    found: list[ProbeTarget] = []
    for component in body.get("components", []):
        component_type = TYPES.get(component["type"])
        values = component.get("values", {})
        if component_type is None or component_type.group != "monitored":
            continue
        if not needs_connection_test(component_type, values):
            continue
        interval = int(float(values.get("probe_seconds") or 60))
        found.append(
            ProbeTarget(
                product,
                environment,
                environment_id,
                str(component["id"]),
                str(component["name"]),
                str(component["type"]),
                dict(values),
                max(interval, MIN_PROBE_SECONDS),
                dict(secrets.get(str(component["id"]), {})),
            )
        )
    return found


def shown_address(target: ProbeTarget) -> str:
    """The address as evidence shows it: scheme, host and path, never a query or credentials."""
    values = target.values
    for key in ("url", "health_url", "status_url"):
        if values.get(key):
            parts = urlsplit(str(values[key]))
            return f"{parts.scheme}://{parts.hostname or ''}{parts.path or ''}"
    if values.get("host"):
        host = str(values["host"])
        port = values.get("port")
        if port and ":" not in host:
            try:
                return f"{host}:{int(float(port))}"
            except (TypeError, ValueError):
                return host
        return host
    brokers = values.get("brokers") or []
    return str(brokers[0]) if brokers else target.name


@dataclass
class ProbeState:
    failures: int = 0
    failing_since: datetime | None = None
    last_ok_at: datetime | None = None
    last_raised: datetime | None = None
    next_at: datetime | None = None
    writes_next_at: datetime | None = None
    # Database monitoring: probes in a row that were slow / had the sessions high, and when each
    # was last raised.
    slow: int = 0
    slow_since: datetime | None = None
    slow_raised: datetime | None = None
    pool: int = 0
    pool_since: datetime | None = None
    pool_raised: datetime | None = None


@dataclass(frozen=True)
class WritesResult:
    """What a database box's read-only user could change (story S-01): empty when it can only
    read, None when it can't be checked; or why the check failed."""

    writes: list[str] | None
    error: str | None = None


@dataclass(frozen=True)
class ProbeOutcome:
    target: ProbeTarget
    result: ConnectionResult
    state: ProbeState
    checked_at: datetime
    # Set when the write check ran with this probe.
    writes: WritesResult | None = None
    # A database box's timings and sessions, when it was signed in to.
    sample: DbSample | None = None


class Probes:
    """Which components are due, what each probe found, and when a failure becomes a
    candidate. The targets follow the saved maps; a component's history is kept while it
    stays on its map with the same settings."""

    def __init__(
        self,
        tester: ConnectionTester,
        *,
        failures_before_incident: int,
        persist_minutes: int,
        group_minutes: int,
        writes_every: timedelta | None = None,
        db: DbThresholds = DEFAULT_DB_THRESHOLDS,
    ) -> None:
        self._tester = tester
        self._failures = failures_before_incident
        self._overrides = AppOverrides()
        self._persist = timedelta(minutes=persist_minutes)
        self._group_minutes = group_minutes
        # How often a database box's write check runs; None: never (story S-01).
        self._writes_every = writes_every
        self._db = db
        # A database box's usual response (ms), refreshed by the signals service.
        self._usual: dict[tuple[uuid.UUID, str], int | None] = {}
        self._targets: dict[tuple[uuid.UUID, str], ProbeTarget] = {}
        self._states: dict[tuple[uuid.UUID, str], ProbeState] = {}

    def set_overrides(self, overrides: AppOverrides) -> None:
        """Per-application failure counts an Admin set; the rest use the server's."""
        self._overrides = overrides

    def _failures_for(self, target: ProbeTarget) -> int:
        found = self._overrides.find(
            target.product, target.environment, "probe_failures_before_incident"
        )
        return self._failures if found is None else found

    def set_targets(self, targets: Iterable[ProbeTarget]) -> None:
        wanted = {t.key: t for t in targets}
        for key, target in wanted.items():
            old = self._targets.get(key)
            if old is None or (old.type, dict(old.values)) != (target.type, dict(target.values)):
                self._states[key] = ProbeState()
        self._states = {k: s for k, s in self._states.items() if k in wanted}
        self._targets = wanted

    def set_usual(self, usual: Mapping[tuple[uuid.UUID, str], int | None]) -> None:
        self._usual = dict(usual)

    @property
    def targets(self) -> list[ProbeTarget]:
        return list(self._targets.values())

    def due(self, now: datetime) -> list[ProbeTarget]:
        found: list[ProbeTarget] = []
        for key, target in self._targets.items():
            next_at = self._states[key].next_at
            if next_at is None or next_at <= now:
                found.append(target)
        return found

    def record(
        self, target: ProbeTarget, result: ConnectionResult, now: datetime
    ) -> tuple[ProbeOutcome, Candidate | None]:
        """Note one probe's result; the candidate to raise, if this failure should be one."""
        state = self._states.setdefault(target.key, ProbeState())
        state.next_at = now + timedelta(seconds=target.interval_seconds)
        if result.ok:
            state.failures, state.failing_since, state.last_raised = 0, None, None
            state.last_ok_at = now
            return ProbeOutcome(target, result, state, now), None
        # Not answering: the response and the sessions can't be judged, the runs start over.
        state.slow = state.pool = 0
        state.slow_since = state.pool_since = state.slow_raised = state.pool_raised = None
        state.failures += 1
        state.failing_since = state.failing_since or now
        raise_now = state.failures >= self._failures_for(target) and (
            state.last_raised is None or now - state.last_raised >= self._persist
        )
        candidate = None
        if raise_now:
            state.last_raised = now
            candidate = self._candidate(target, result, state, now)
        return ProbeOutcome(target, result, state, now), candidate

    def _candidate(
        self, target: ProbeTarget, result: ConnectionResult, state: ProbeState, now: datetime
    ) -> Candidate:
        since = state.failing_since or now
        component = probe_component(target.component_id)
        address = shown_address(target)
        line = f"{target.name} ({address}): {result.detail}"
        key = f"probe|{target.product}|{target.environment}|{target.component_id}|{now.isoformat()}"
        return Candidate(
            id=deterministic_ulid(now, key),
            product=target.product,
            environment=target.environment,
            kind="unreachable",
            component=component,
            group_key=anomaly_group_key(component, since, self._group_minutes),
            first_seen=since,
            last_seen=now,
            count=state.failures,
            persisted_minutes=int((now - since).total_seconds() // 60),
            details={
                "name": target.name,
                "type": target.type,
                "component_id": target.component_id,
                "address": address,
                "detail": result.detail,
                "failures": state.failures,
                "down_since": since.isoformat(),
            },
            evidence=[
                EvidenceLine(
                    signal_id=deterministic_ulid(now, f"{key}|evidence"),
                    time=now,
                    level="error",
                    component=component,
                    line=line[:4000],
                )
            ],
            raised_at=now,
        )

    def record_sample(
        self, target: ProbeTarget, sample: DbSample, now: datetime
    ) -> list[Candidate]:
        """Judge one database sample: the candidates to raise (db_slow, db_pool), if its run of
        slow probes or of high sessions has reached the threshold."""
        state = self._states.setdefault(target.key, ProbeState())
        t = self._db
        usual = self._usual.get(target.key)
        response = sample.response_ms
        pct = sessions_pct(sample.sessions_used, sample.sessions_max)
        found: list[Candidate] = []
        if is_slow(response, usual, t):
            state.slow += 1
            state.slow_since = state.slow_since or now
            if state.slow >= t.slow_probes and self._due_again(state.slow_raised, now):
                state.slow_raised = now
                found.append(
                    self._db_candidate(
                        "db_slow",
                        target,
                        now,
                        state.slow_since,
                        state.slow,
                        {
                            "response_ms": response,
                            "connect_ms": sample.connect_ms,
                            "query_ms": sample.query_ms,
                            "usual_ms": usual,
                            "ratio": ratio_of(response, usual),
                        },
                    )
                )
        else:
            state.slow, state.slow_since, state.slow_raised = 0, None, None
        if is_pool_high(pct, t):
            state.pool += 1
            state.pool_since = state.pool_since or now
            if state.pool >= t.pool_probes and self._due_again(state.pool_raised, now):
                state.pool_raised = now
                found.append(
                    self._db_candidate(
                        "db_pool",
                        target,
                        now,
                        state.pool_since,
                        state.pool,
                        {
                            "sessions_used": sample.sessions_used,
                            "sessions_max": sample.sessions_max,
                            "sessions_pct": pct,
                        },
                    )
                )
        else:
            state.pool, state.pool_since, state.pool_raised = 0, None, None
        return found

    def _due_again(self, last_raised: datetime | None, now: datetime) -> bool:
        return last_raised is None or now - last_raised >= self._persist

    def _db_candidate(
        self,
        kind: CandidateKind,
        target: ProbeTarget,
        now: datetime,
        since: datetime,
        probes: int,
        measured: dict[str, Any],
    ) -> Candidate:
        component = probe_component(target.component_id)
        details: dict[str, Any] = {
            "name": target.name,
            "type": target.type,
            "engine": str(target.values.get("engine") or "database"),
            "address": shown_address(target),
            "probes": probes,
            **measured,
        }
        text = slow_text(details) if kind == "db_slow" else pool_text(details)
        key = (
            f"probe|{target.product}|{target.environment}|{target.component_id}|{kind}"
            f"|{now.isoformat()}"
        )
        return Candidate(
            id=deterministic_ulid(now, key),
            product=target.product,
            environment=target.environment,
            kind=kind,
            component=component,
            group_key=anomaly_group_key(component, since, self._group_minutes),
            first_seen=since,
            last_seen=now,
            count=probes,
            persisted_minutes=int((now - since).total_seconds() // 60),
            details=details,
            evidence=[
                EvidenceLine(
                    signal_id=deterministic_ulid(now, f"{key}|evidence"),
                    time=now,
                    level="warn",
                    component=component,
                    line=text[:4000],
                )
            ],
            raised_at=now,
        )

    async def run_due(self, now: datetime) -> tuple[list[ProbeOutcome], list[Candidate]]:
        due = self.due(now)
        limit = asyncio.Semaphore(MAX_CONCURRENT_PROBES)

        async def one(target: ProbeTarget) -> tuple[ConnectionResult, DbSample | None]:
            async with limit:
                # A database or Kafka signs in read-only with its own credentials (story M-10);
                # a database is timed besides.
                if target.type == "database":
                    return await self._tester.probe_database(target.values, target.secrets)
                return await self._tester.test(target.type, target.values, target.secrets), None

        probed = await asyncio.gather(*(one(t) for t in due))
        results = [result for result, _ in probed]
        samples = [sample for _, sample in probed]
        answered = [t for t, r in zip(due, results, strict=True) if r.ok]
        writes = await self._check_writes(answered, now, limit)
        outcomes: list[ProbeOutcome] = []
        candidates: list[Candidate] = []
        for target, result, sample in zip(due, results, samples, strict=True):
            outcome, candidate = self.record(target, result, now)
            if target.key in writes:
                outcome = replace(outcome, writes=writes[target.key])
            if sample is not None and result.ok:
                outcome = replace(outcome, sample=sample)
                candidates.extend(self.record_sample(target, sample, now))
            outcomes.append(outcome)
            if candidate is not None:
                candidates.append(candidate)
        return outcomes, candidates

    async def _check_writes(
        self, answered: list[ProbeTarget], now: datetime, limit: asyncio.Semaphore
    ) -> dict[tuple[uuid.UUID, str], WritesResult]:
        """The write check of each answering database box that is due for one (story S-01)."""
        if self._writes_every is None:
            return {}

        def is_due(target: ProbeTarget) -> bool:
            next_at = self._states.setdefault(target.key, ProbeState()).writes_next_at
            return next_at is None or next_at <= now

        due = [t for t in answered if t.type == "database" and is_due(t)]

        async def one(target: ProbeTarget) -> WritesResult:
            async with limit:
                try:
                    return WritesResult(
                        await self._tester.database_writes(target.values, target.secrets)
                    )
                except Exception as exc:  # the check failing is itself worth showing
                    return WritesResult(None, (str(exc) or type(exc).__name__)[:300])

        found = await asyncio.gather(*(one(t) for t in due))
        for target in due:
            self._states[target.key].writes_next_at = now + self._writes_every
        return {t.key: r for t, r in zip(due, found, strict=True)}


@dataclass(frozen=True)
class Recovery:
    """A component that answered its probe after it had stopped answering."""

    target: ProbeTarget
    down_since: datetime
    answered_at: datetime

    @property
    def down_seconds(self) -> int:
        return max(int((self.answered_at - self.down_since).total_seconds()), 0)


async def save_probes(
    session_factory: async_sessionmaker[AsyncSession], outcomes: Iterable[ProbeOutcome]
) -> list[Recovery]:
    """Write each probe's result for the map. Returns the components that answer again, read
    from the stored row (not memory), so a restart while a box is down doesn't lose its recovery."""
    outcomes = list(outcomes)
    recovered: list[Recovery] = []
    if not outcomes:
        return recovered
    async with session_factory() as session:
        for outcome in outcomes:
            target, state = outcome.target, outcome.state
            row = await session.scalar(
                select(ComponentProbe).where(
                    ComponentProbe.environment_id == target.environment_id,
                    ComponentProbe.component_id == target.component_id,
                )
            )
            if row is None:
                row = ComponentProbe(
                    environment_id=target.environment_id, component_id=target.component_id
                )
                session.add(row)
            was_down_since = row.failing_since if row.ok is False else None
            if outcome.result.ok and row.ok is False:
                recovered.append(
                    Recovery(target, was_down_since or outcome.checked_at, outcome.checked_at)
                )
            row.ok = outcome.result.ok
            row.detail = outcome.result.detail[:300]
            row.latency_ms = outcome.result.latency_ms
            row.failures = state.failures
            # A restart while it is down starts a new run in memory; the stored start is older.
            row.failing_since = None if outcome.result.ok else was_down_since or state.failing_since
            row.last_ok_at = state.last_ok_at or row.last_ok_at
            row.interval_seconds = target.interval_seconds
            row.checked_at = outcome.checked_at
            if outcome.writes is not None:
                row.writes = outcome.writes.writes
                row.writes_error = outcome.writes.error
                row.writes_checked_at = outcome.checked_at
            if target.type == "database":
                sample = outcome.sample
                await add_sample(
                    session,
                    product=target.product,
                    environment=target.environment,
                    component_id=target.component_id,
                    at=outcome.checked_at,
                    ok=outcome.result.ok,
                    connect_ms=sample.connect_ms if sample else None,
                    query_ms=sample.query_ms if sample else None,
                    sessions_used=sample.sessions_used if sample else None,
                    sessions_max=sample.sessions_max if sample else None,
                    own_sessions=sample.own_sessions if sample else None,
                    detail=outcome.result.detail,
                )
                if sample is not None and sample.activity is not None:
                    await save_activity(session, target, sample.activity, outcome.checked_at)
        await session.commit()
    return recovered


async def save_activity(
    session: AsyncSession, target: ProbeTarget, activity: DbActivity, at: datetime
) -> None:
    """Keep a database box's latest sessions and slowest queries, replacing the last (B3)."""
    row = await session.scalar(
        select(DbActivityRow).where(
            DbActivityRow.product == target.product,
            DbActivityRow.environment == target.environment,
            DbActivityRow.component_id == target.component_id,
        )
    )
    if row is None:
        row = DbActivityRow(
            product=target.product,
            environment=target.environment,
            component_id=target.component_id,
        )
        session.add(row)
    row.at = at
    row.sessions = activity.sessions
    row.slow_queries = activity.slow_queries
    row.note = activity.note


async def load_usual(
    session_factory: async_sessionmaker[AsyncSession],
    targets: Iterable[ProbeTarget],
    now: datetime,
) -> dict[tuple[uuid.UUID, str], int | None]:
    """The usual response of each database box among `targets`, from its last 7 days of samples."""
    wanted = [t for t in targets if t.type == "database"]
    found: dict[tuple[uuid.UUID, str], int | None] = {}
    async with session_factory() as session:
        for product, environment in {(t.product, t.environment) for t in wanted}:
            usual = await usual_by_component(session, now, product=product, environment=environment)
            for target in wanted:
                if (target.product, target.environment) == (product, environment):
                    found[target.key] = usual.get((environment, target.component_id))
    return found
