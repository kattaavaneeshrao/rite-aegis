"""What the rule-free checks have in common: a condition that starts, holds and stops.

Each check reports "this condition holds now" or "it stopped". The first report raises a
candidate. If the condition still holds ANOMALY_PERSIST_MINUTES later it is raised once more,
with `persisted_minutes` set: that is what the fallback opens U01 for when the Detect agent
can't decide (detection plan 7.4). Both share one group key, so the Detection workflow treats
them as one anomaly.
"""

from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from aegis_connector.events import deterministic_ulid
from pydantic import JsonValue

from app.core.config import Settings
from app.schemas.signals import (
    MAX_EVIDENCE_LINES,
    Candidate,
    CandidateKind,
    EvidenceLine,
    anomaly_group_key,
)


@dataclass(frozen=True, slots=True)
class AnomalySettings:
    new_error_lookback: timedelta
    new_error_min_lines: int
    new_error_quiet: timedelta
    spike_factor: float
    spike_min_per_minute: int
    silence: timedelta
    min_baseline_days: int
    persist: timedelta
    group_minutes: int

    @classmethod
    def from_settings(cls, s: Settings) -> "AnomalySettings":
        return cls(
            new_error_lookback=timedelta(hours=s.new_error_lookback_hours),
            new_error_min_lines=s.new_error_min_lines,
            new_error_quiet=timedelta(hours=s.new_error_quiet_hours),
            spike_factor=s.rate_spike_factor,
            spike_min_per_minute=s.rate_spike_min_per_minute,
            silence=timedelta(seconds=s.silence_seconds),
            min_baseline_days=s.anomaly_min_baseline_days,
            persist=timedelta(minutes=s.anomaly_persist_minutes),
            group_minutes=s.anomaly_group_minutes,
        )


@dataclass(slots=True)
class _Condition:
    kind: CandidateKind
    product: str
    environment: str
    component: str
    key: str
    started: datetime
    last_held: datetime
    entity: str | None
    details: dict[str, JsonValue]
    evidence: deque[EvidenceLine] = field(default_factory=lambda: deque(maxlen=MAX_EVIDENCE_LINES))
    count: int = 0
    persisted_raised: bool = False


ConditionKey = tuple[str, str, str, str, str]


class Conditions:
    def __init__(
        self,
        config: AnomalySettings,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._config = config
        self._now = now
        self._active: dict[ConditionKey, _Condition] = {}

    def hold(
        self,
        kind: CandidateKind,
        *,
        product: str,
        environment: str,
        component: str,
        key: str,
        at: datetime,
        evidence: Iterable[EvidenceLine],
        details: dict[str, JsonValue],
        entity: str | None = None,
    ) -> Candidate | None:
        """The condition holds at `at`. Returns a candidate when it starts, and once more when it
        has held for the persist window."""
        ck: ConditionKey = (kind, product, environment, component, key)
        condition = self._active.get(ck)
        started = condition is None
        if condition is None:
            condition = self._active[ck] = _Condition(
                kind, product, environment, component, key, at, at, entity, details
            )
        condition.last_held = max(condition.last_held, at)
        condition.details = details
        for line in evidence:
            condition.evidence.append(line)
            condition.count += 1
        if not condition.evidence:
            return None  # a candidate needs at least one line to show
        if started:
            return self._candidate(condition, persisted_minutes=0)
        held = condition.last_held - condition.started
        if not condition.persisted_raised and held >= self._config.persist:
            condition.persisted_raised = True
            return self._candidate(condition, persisted_minutes=int(held.total_seconds() // 60))
        return None

    def release(
        self, kind: CandidateKind, product: str, environment: str, component: str, key: str
    ) -> None:
        self._active.pop((kind, product, environment, component, key), None)

    def is_active(
        self, kind: CandidateKind, product: str, environment: str, component: str, key: str
    ) -> bool:
        return (kind, product, environment, component, key) in self._active

    def release_idle(self, now: datetime, kinds: Iterable[CandidateKind], idle: timedelta) -> None:
        """Conditions of these kinds not held for `idle` have stopped."""
        wanted = set(kinds)
        for ck, condition in list(self._active.items()):
            if condition.kind in wanted and now - condition.last_held >= idle:
                del self._active[ck]

    def active(self) -> int:
        return len(self._active)

    def _candidate(self, c: _Condition, *, persisted_minutes: int) -> Candidate:
        lines = list(c.evidence)
        return Candidate(
            id=deterministic_ulid(
                c.last_held, f"{c.kind}|{c.environment}|{c.component}|{c.key}|{persisted_minutes}"
            ),
            product=c.product,
            environment=c.environment,
            kind=c.kind,
            component=c.component,
            entity=c.entity,
            group_key=anomaly_group_key(c.component, c.started, self._config.group_minutes),
            first_seen=min(c.started, lines[0].time),
            last_seen=max(c.last_held, lines[-1].time),
            count=max(c.count, 1),
            persisted_minutes=persisted_minutes,
            details=c.details,
            evidence=lines,
            raised_at=self._now(),
        )
