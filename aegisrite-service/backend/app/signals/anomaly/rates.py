"""Error-rate spikes and silence: a component's minute against its usual one (detection plan 6.2).

Lines are counted per component per minute (by the lines' own times). A closed minute with at
least RATE_SPIKE_MIN_PER_MINUTE errors and over RATE_SPIKE_FACTOR times the component's baseline
for that hour of day is a spike. A component whose baseline expects at least one line a minute
and that has sent nothing for SILENCE_SECONDS is silent. Both need a baseline that has seen at
least ANOMALY_MIN_BASELINE_DAYS days; until then they stay cold and raise nothing.

Baselines are learned while running, so nobody has to run anything: the first closed minute of a
component's hour starts its baseline, each normal minute (and each minute it sent nothing) nudges
the hour's averages, and each new day it is seen counts one more day. Nothing is learned from old
logs.
"""

from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

from aegis_connector.events import SignalEvent

from app.schemas.signals import MAX_EVIDENCE_LINES, Candidate, EvidenceLine
from app.services.app_settings import AppOverrides
from app.signals.anomaly.conditions import AnomalySettings, Conditions
from app.signals.prefilter import evidence_line

ERROR_LEVELS = frozenset({"error", "fatal"})
# How much one normal minute moves its hour's running average.
LEARNING_RATE = 0.01
# Minutes without a line, counted into the baselines when the component speaks again, at most.
MAX_QUIET_MINUTES = 24 * 60
BaselineKey = tuple[str, str, str, int]  # product, environment, component, UTC hour
SourceKey = tuple[str, str, str]  # product, environment, component


@dataclass(slots=True)
class Baseline:
    lines_per_minute: float
    errors_per_minute: float
    samples: int  # days seen
    dirty: bool = False
    # The last day counted in `samples`; None: not known (a baseline saved by an older version).
    last_day: date | None = None

    def nudge(self, lines: int, errors: int, day: date | None) -> None:
        """One more closed minute of this hour: move the averages, and count a new day (a
        minute it sent nothing, `day` None, counts no day)."""
        if day is not None and self.last_day != day:
            self.samples += 1
            self.last_day = day
        self.lines_per_minute += LEARNING_RATE * (lines - self.lines_per_minute)
        self.errors_per_minute += LEARNING_RATE * (errors - self.errors_per_minute)
        self.dirty = True


@dataclass(slots=True)
class _Minute:
    minute: int | None = None
    closed: int | None = None  # the last minute closed, to count the quiet ones after it
    lines: int = 0
    errors: int = 0
    last_line: EvidenceLine | None = None
    last_seen: datetime | None = None
    recent_errors: deque[EvidenceLine] = field(
        default_factory=lambda: deque(maxlen=MAX_EVIDENCE_LINES)
    )


def _minute(at: datetime) -> int:
    return int(at.timestamp() // 60)


def _minute_start(minute: int) -> datetime:
    return datetime.fromtimestamp(minute * 60, UTC)


class Rates:
    def __init__(self, config: AnomalySettings, conditions: Conditions) -> None:
        self._config = config
        self._conditions = conditions
        self._overrides = AppOverrides()
        self.baselines: dict[BaselineKey, Baseline] = {}
        self._sources: dict[SourceKey, _Minute] = {}

    def set_overrides(self, overrides: AppOverrides) -> None:
        """Per-application silence timeouts an Admin set; the rest use the server's."""
        self._overrides = overrides

    def _silence(self, key: SourceKey) -> timedelta:
        found = self._overrides.find(key[0], key[1], "silence_seconds")
        return self._config.silence if found is None else timedelta(seconds=found)

    def observe(self, event: SignalEvent) -> list[Candidate]:
        component = event.component_instance_id or "unknown"
        key: SourceKey = (event.product, event.environment, component)
        state = self._sources.setdefault(key, _Minute())
        minute = _minute(event.time)
        out: list[Candidate] = []
        if state.minute is not None and minute > state.minute:
            out += self._close(key, state)
        if state.minute is None or minute > state.minute:
            state.minute, state.lines, state.errors = minute, 0, 0
        line = evidence_line(event)
        state.lines += 1
        if event.level in ERROR_LEVELS:
            state.errors += 1
            state.recent_errors.append(line)
        state.last_line = line
        state.last_seen = max(state.last_seen or event.time, event.time)
        # A source that sends again is no longer silent.
        self._conditions.release("silence", *key, "silence")
        return out

    def tick(self, now: datetime) -> list[Candidate]:
        """Close minutes nobody else will close, and look for silence."""
        out: list[Candidate] = []
        current = _minute(now)
        for key, state in self._sources.items():
            if state.minute is not None and state.minute < current - 1:
                out += self._close(key, state)
                state.minute, state.lines, state.errors = None, 0, 0
            baseline = self._warm(key, now.hour)
            if baseline is None or baseline.lines_per_minute < 1 or state.last_seen is None:
                continue
            silent = now - state.last_seen
            if silent >= self._silence(key) and state.last_line is not None:
                candidate = self._conditions.hold(
                    "silence",
                    product=key[0],
                    environment=key[1],
                    component=key[2],
                    key="silence",
                    at=now,
                    evidence=[] if self._has_evidence(key) else [state.last_line],
                    details={
                        "silent_seconds": int(silent.total_seconds()),
                        "expected_per_minute": round(baseline.lines_per_minute, 2),
                    },
                )
                if candidate:
                    out.append(candidate)
        return out

    def _has_evidence(self, key: SourceKey) -> bool:
        # The condition already shows the last line; don't repeat it on every tick.
        return self._conditions.is_active("silence", *key, "silence")

    def _close(self, key: SourceKey, state: _Minute) -> list[Candidate]:
        if state.minute is None:
            raise RuntimeError("a minute must be open here")
        self._learn_quiet(key, state)
        state.closed = state.minute
        start = _minute_start(state.minute)
        at = start + timedelta(minutes=1)
        hour = start.hour
        rate = state.errors
        baseline = self._warm(key, hour)
        if baseline is None:
            # Cold: learn the minute (starting the hour's baseline if it has none).
            known = self.baselines.get((*key, hour))
            if known is None:
                self.baselines[(*key, hour)] = Baseline(
                    float(state.lines), float(state.errors), 1, dirty=True, last_day=start.date()
                )
            else:
                known.nudge(state.lines, state.errors, start.date())
            state.recent_errors.clear()
            return []
        threshold = max(
            float(self._config.spike_min_per_minute),
            self._config.spike_factor * baseline.errors_per_minute,
        )
        if rate >= threshold:
            candidate = self._conditions.hold(
                "rate_spike",
                product=key[0],
                environment=key[1],
                component=key[2],
                key="rate",
                at=at,
                evidence=list(state.recent_errors),
                details={
                    "errors_per_minute": rate,
                    "baseline_per_minute": round(baseline.errors_per_minute, 2),
                    "factor": self._config.spike_factor,
                },
            )
            state.recent_errors.clear()
            return [candidate] if candidate else []
        self._conditions.release("rate_spike", *key, "rate")
        # A normal minute nudges the hour's averages, so baselines follow slow change.
        baseline.nudge(state.lines, state.errors, start.date())
        state.recent_errors.clear()
        return []

    def _learn_quiet(self, key: SourceKey, state: _Minute) -> None:
        """The minutes since the last one closed in which the component sent nothing are
        minutes of zero lines: without them a component that logs now and then would look
        busier than it is (and silent when it isn't)."""
        if state.minute is None:
            raise RuntimeError("a minute must be open here")
        if state.closed is None:
            return
        first = max(state.closed + 1, state.minute - MAX_QUIET_MINUTES)
        for minute in range(first, state.minute):
            start = _minute_start(minute)
            baseline = self.baselines.get((*key, start.hour))
            if baseline is not None:
                baseline.nudge(0, 0, None)

    def _warm(self, key: SourceKey, hour: int) -> Baseline | None:
        baseline = self.baselines.get((*key, hour))
        if baseline is None or baseline.samples < self._config.min_baseline_days:
            return None
        return baseline

    def warm_sources(self) -> int:
        needed = self._config.min_baseline_days
        return sum(1 for b in self.baselines.values() if b.samples >= needed)

    def dirty(self) -> list[tuple[BaselineKey, Baseline]]:
        return [(key, b) for key, b in self.baselines.items() if b.dirty]
