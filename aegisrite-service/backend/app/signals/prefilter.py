"""The pre-filter: rule conditions over normalised signals, raising candidates (story 05).

No AI is involved. For each enabled rule of the signal's product it checks the rule's `match`
(every condition given must hold), finds the entity the rule fired on, and counts matching lines
per rule and entity over the threshold's window, using the lines' own times so lines read late
or in a burst count as they happened:

- **full** match: the threshold is reached. A fault that keeps happening raises again at most
  once per threshold window; the Detection workflow turns those into repeats on the open incident.
- **partial** match: matching lines below the threshold (when the rule sets `partial_after`),
  raised at most once per grouping window. The agent decides on it; the fallback never opens one.

State is in memory, bounded, and rebuilt from the stream after a restart; a missed count after a
restart only delays a threshold, it never invents one.

A rule whose entity (usually the table) isn't in the line doesn't vanish (review S2-03). It fires
on the next thing the line does name: a value its own pattern captured (F04's `xdm_object`), else
the component, else the request id. The candidate says so in `details.entity_from`, and the
Detection fallback opens it as Suspected, because the rule's plan wants a table it hasn't got.
Every such match is counted in `aegis_rule_matches_without_entity_total`, and logged at WARNING
at most once a minute per rule.
"""

import logging
import re
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from aegis_connector.events import SignalEvent, deterministic_ulid
from prometheus_client import Counter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.catalog import Rule
from app.models.product import Product
from app.schemas.incident import ENTITY_PATTERN
from app.schemas.rule_detection import RuleDetection
from app.schemas.signals import (
    MAX_EVIDENCE_LINES,
    MAX_LINE_CHARS,
    Candidate,
    EvidenceLine,
    rule_group_key,
)

logger = logging.getLogger(__name__)
_ENTITY = re.compile(ENTITY_PATTERN)
MAX_TRACKED = 50_000
WARN_EVERY_SECONDS = 60.0

# Here rather than in app.core.metrics, which this change doesn't own; the signals service
# serves the default registry, so it is exposed with the others.
RULE_MATCHES_WITHOUT_ENTITY = Counter(
    "aegis_rule_matches_without_entity_total",
    "Rule matches whose line names no entity (table), by what the rule fired on instead.",
    ["product", "rule", "result"],  # result: fallback (xdm_object, component, ...), dropped
)


@dataclass(frozen=True, slots=True)
class CompiledRule:
    product: str
    code: str
    detection: RuleDetection


@dataclass(slots=True)
class _Count:
    # Times of the matching lines inside the window, since the last full candidate: what is
    # counted, bounded by the threshold (or the evidence cap, if larger). The evidence kept is
    # only the latest MAX_EVIDENCE_LINES of them.
    times: deque[datetime] = field(default_factory=deque)
    lines: deque[EvidenceLine] = field(default_factory=deque)
    last_full: datetime | None = None
    last_partial: datetime | None = None


def _labels(event: SignalEvent) -> dict[str, Any]:
    labels = event.data.get("labels")
    return dict(labels) if isinstance(labels, dict) else {}


def _attributes(event: SignalEvent) -> dict[str, Any]:
    attributes = event.data.get("attributes")
    return dict(attributes) if isinstance(attributes, dict) else {}


def _message(event: SignalEvent) -> str:
    message = event.data.get("message")
    return message if isinstance(message, str) else ""


def evidence_line(event: SignalEvent) -> EvidenceLine:
    return EvidenceLine(
        signal_id=event.id,
        time=event.time,
        level=event.level,
        component=event.component_instance_id,
        request_id=event.request_id,
        line=_message(event)[:MAX_LINE_CHARS],
    )


class PreFilter:
    def __init__(
        self,
        rules: Iterable[CompiledRule] = (),
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        max_tracked: int = MAX_TRACKED,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._now = now
        self._max_tracked = max_tracked
        self._rules: dict[str, list[CompiledRule]] = {}
        self._counts: OrderedDict[tuple[str, str, str, str], _Count] = OrderedDict()
        # Per product and rule: when the last "no entity" warning was logged, and how many
        # matches went unlogged since.
        self._clock = clock
        self._warned: dict[tuple[str, str], tuple[float, int]] = {}
        self.set_rules(rules)

    def set_rules(self, rules: Iterable[CompiledRule]) -> None:
        """Replace the rules, e.g. after a pack sync. Counts of rules no longer enabled go."""
        by_product: dict[str, list[CompiledRule]] = {}
        for rule in rules:
            if rule.detection.enabled:
                by_product.setdefault(rule.product, []).append(rule)
        self._rules = by_product
        live = {(r.product, r.code) for rs in by_product.values() for r in rs}
        for key in [k for k in self._counts if (k[0], k[2]) not in live]:
            del self._counts[key]

    @property
    def rule_count(self) -> int:
        return sum(len(rules) for rules in self._rules.values())

    def observe(self, event: SignalEvent) -> list[Candidate]:
        candidates: list[Candidate] = []
        for rule in self._rules.get(event.product, ()):
            matched, groups = self._matches(rule.detection, event)
            if not matched:
                continue
            found = self._entity(rule.detection.entity, event, groups)
            if found is None:
                self._without_entity(rule, event, None)
                continue
            entity, entity_from = found
            if entity_from is not None:
                self._without_entity(rule, event, (entity, entity_from))
            candidate = self._count(rule, entity, event, entity_from)
            if candidate is not None:
                candidates.append(candidate)
        return candidates

    @staticmethod
    def _matches(detection: RuleDetection, event: SignalEvent) -> tuple[bool, dict[str, str]]:
        m = detection.match
        if m.level and event.level not in m.level:
            return False, {}
        if m.component and event.component_instance_id not in m.component:
            return False, {}
        if m.label_values:
            attributes, labels = _attributes(event), _labels(event)
            for name, allowed in m.label_values.items():
                value = attributes.get(name, labels.get(name))
                if not isinstance(value, str) or value not in allowed:
                    return False, {}
        groups: dict[str, str] = {}
        if m.pattern is not None:
            found = m.pattern.search(_message(event))
            if found is None:
                return False, {}
            groups = {k: v for k, v in found.groupdict().items() if v is not None}
        return True, groups

    @staticmethod
    def _entity(
        name: str, event: SignalEvent, groups: dict[str, str]
    ) -> tuple[str, str | None] | None:
        """The rule's entity and None; or, when the line doesn't name it, what to fire on
        instead and where that came from; or None when the line names nothing usable."""
        candidates: list[object] = []
        if name == "entity_id":
            candidates.append(event.entity_id)
        candidates += [_attributes(event).get(name), _labels(event).get(name), groups.get(name)]
        for value in candidates:
            if isinstance(value, str) and _ENTITY.match(value):
                return value, None
        fallbacks: list[tuple[str, object]] = [
            (group, value) for group, value in groups.items() if group not in (name, "entity_id")
        ]
        fallbacks += [("component", event.component_instance_id), ("request_id", event.request_id)]
        for source, value in fallbacks:
            if isinstance(value, str) and _ENTITY.match(value):
                return value, source
        return None

    def _without_entity(
        self, rule: CompiledRule, event: SignalEvent, instead: tuple[str, str] | None
    ) -> None:
        """Count a match whose line names no entity, and warn at most once a minute per rule."""
        result = instead[1] if instead else "dropped"
        RULE_MATCHES_WITHOUT_ENTITY.labels(rule.product, rule.code, result).inc()
        key = (rule.product, rule.code)
        now = self._clock()
        last = self._warned.get(key)
        if last is not None and now - last[0] < WARN_EVERY_SECONDS:
            self._warned[key] = (last[0], last[1] + 1)
            return
        self._warned[key] = (now, 0)
        outcome = (
            f"raised on its {instead[1]} {instead[0]} instead" if instead else "nothing raised"
        )
        more = f" ({last[1]} more since the last warning)" if last and last[1] else ""
        logger.warning(
            "Rule %s matched a %s/%s line (signal %s) that names no %s; %s%s",
            rule.code,
            event.product,
            event.environment,
            event.id,
            rule.detection.entity,
            outcome,
            more,
        )

    def _count(
        self, rule: CompiledRule, entity: str, event: SignalEvent, entity_from: str | None = None
    ) -> Candidate | None:
        d = rule.detection
        key = (event.product, event.environment, rule.code, entity)
        state = self._counts.get(key)
        if state is None:
            state = self._counts[key] = _Count()
            if len(self._counts) > self._max_tracked:
                self._counts.popitem(last=False)
        else:
            self._counts.move_to_end(key)

        window = timedelta(seconds=d.threshold.within_seconds)
        state.times.append(event.time)
        state.lines.append(evidence_line(event))
        while state.times and event.time - state.times[0] > window:
            state.times.popleft()
        while len(state.times) > max(d.threshold.count, MAX_EVIDENCE_LINES):
            state.times.popleft()
        while state.lines and (
            event.time - state.lines[0].time > window or len(state.lines) > MAX_EVIDENCE_LINES
        ):
            state.lines.popleft()
        count = len(state.times)

        if count >= d.threshold.count and (
            state.last_full is None or event.time - state.last_full >= window
        ):
            candidate = self._candidate(
                rule, entity, event, "full", list(state.lines), count, state.times[0], entity_from
            )
            state.last_full = event.time
            state.times.clear()
            state.lines.clear()
            return candidate
        grouping = timedelta(seconds=d.grouping_window_seconds)
        if (
            d.partial_after is not None
            and d.partial_after <= count < d.threshold.count
            and (state.last_partial is None or event.time - state.last_partial >= grouping)
        ):
            state.last_partial = event.time
            return self._candidate(
                rule,
                entity,
                event,
                "partial",
                list(state.lines),
                count,
                state.times[0],
                entity_from,
            )
        return None

    def _candidate(
        self,
        rule: CompiledRule,
        entity: str,
        event: SignalEvent,
        match: str,
        lines: list[EvidenceLine],
        count: int,
        first_seen: datetime,
        entity_from: str | None,
    ) -> Candidate:
        details: dict[str, Any] = {"threshold": rule.detection.threshold.count}
        if entity_from is not None:
            # Not the rule's own entity: what the line named instead (review S2-03).
            details["entity_from"] = entity_from
        return Candidate(
            id=deterministic_ulid(event.time, f"{rule.code}|{entity}|{match}|{event.id}"),
            product=event.product,
            environment=event.environment,
            kind="rule_match",
            rule_code=rule.code,
            match=match,  # type: ignore[arg-type]
            component=event.component_instance_id,
            entity=entity,
            group_key=rule_group_key(rule.code, entity),
            first_seen=first_seen,
            last_seen=event.time,
            count=count,
            details=details,
            evidence=lines,
            raised_at=self._now(),
        )


async def load_rules(
    session_factory: async_sessionmaker[AsyncSession], products: Iterable[str]
) -> list[CompiledRule]:
    """The enabled rules with a detection block, as the pack sync wrote them (G5)."""
    async with session_factory() as session:
        rows = await session.execute(
            select(Product.key, Rule.code, Rule.detection)
            .join(Product, Rule.product_id == Product.id)
            .where(Product.key.in_(list(products)), Rule.enabled.is_(True))
            .where(Rule.detection.is_not(None))
            .order_by(Product.key, Rule.code)
        )
        compiled: list[CompiledRule] = []
        for product, code, detection in rows:
            try:
                parsed = RuleDetection.model_validate(detection)
            except ValueError:
                logger.exception("Rule %s/%s has an unreadable detection block", product, code)
                continue
            compiled.append(CompiledRule(str(product), str(code), parsed))
        return compiled
