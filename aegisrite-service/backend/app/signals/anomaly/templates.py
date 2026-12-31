"""New error types: error lines whose log template Aegis hasn't seen (detection plan 6.2).

Warn, error and fatal lines are masked (numbers, hex, ids, addresses, quoted values) and mined
into templates with Drain, one miner per component. An error or fatal template first seen less
than NEW_ERROR_LOOKBACK_HOURS ago that reaches NEW_ERROR_MIN_LINES lines is a new error type, from
the first day: no rule and no learned history is needed (how error trackers work: a pattern's
first appearance is reported, its repeats join it). A Drain cluster keeps the id it was first
given even as its template generalises ("4096 bytes" -> "<*> bytes"), so one error type is only
new once. Warn templates are recorded but never raised.

A noisy application can have a quiet start (NEW_ERROR_QUIET_HOURS): for that long after Aegis
first sees an environment's errors it only learns their patterns, and patterns first seen in
that time are never new. Both settings can be overridden per application.

A pattern a person muted (app.services.error_patterns) is still recorded and counted, but never
raised.

Every environment's lines are also counted per template per UTC hour (`hourly`), for the
console's Log Patterns view (console plan C3). Those counts never decide anything here.
"""

import hashlib
import json
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from aegis_connector.events import SignalEvent
from drain3 import TemplateMiner
from drain3.masking import MaskingInstruction
from drain3.template_miner_config import TemplateMinerConfig

from app.schemas.signals import MAX_EVIDENCE_LINES, Candidate, EvidenceLine
from app.services.app_settings import AppOverrides
from app.signals.anomaly.conditions import AnomalySettings, Conditions
from app.signals.prefilter import evidence_line

# Mined into templates (and counted for the Log Patterns view) ...
ERROR_LEVELS = frozenset({"warn", "error", "fatal"})
# ... and raised when new.
RAISED_LEVELS = frozenset({"error", "fatal"})
MASKS = (
    (r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", "ID"),
    (r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b", "IP"),
    (r"\b0x[0-9a-fA-F]+\b|\b[0-9a-fA-F]{16,}\b", "HEX"),
    (r"\"[^\"]*\"|'[^']*'", "STR"),
    # Not after a letter or hyphen: RS-TGT-040 and ORA-04031 are codes, and stay distinct.
    (r"(?<![A-Za-z0-9_\-])\d+(?:\.\d+)?(?:ms|s|kb|mb|gb|%)?(?![A-Za-z0-9_])", "NUM"),
)
TemplateKey = tuple[str, str, str, str]  # product, environment, component, template id
HourKey = tuple[str, str, str, str, datetime]  # a template key and the UTC hour it starts


@dataclass(slots=True)
class HourCount:
    """Lines of one template in one UTC hour, as seen since this process started."""

    template: str
    count: int = 0
    dirty: bool = True


def hour_of(moment: datetime) -> datetime:
    return moment.replace(minute=0, second=0, microsecond=0)


@dataclass(slots=True)
class TemplateRecord:
    template: str
    first_seen: datetime
    last_seen: datetime
    count: int
    dirty: bool = True
    # Not saved: the latest lines, so a new type's first candidate shows all of them.
    recent: deque[EvidenceLine] = field(default_factory=lambda: deque(maxlen=MAX_EVIDENCE_LINES))
    raised: bool = False


MESSAGE_KEYS = ("msg", "message", "error", "error_message")


def template_text(event: SignalEvent) -> str | None:
    """What to mine for a line. A JSON line is its message field, with its event and error code
    in front: mined whole, the masks would turn every JSON line into the same row of <STR>s
    (seen on RiteSync's DEV logs, 14 Oct 2026)."""
    message = event.data.get("message")
    if not isinstance(message, str) or not message.strip():
        return None
    if not message.lstrip().startswith("{"):
        return message
    try:
        fields = json.loads(message)
    except ValueError:
        return message
    if not isinstance(fields, dict):
        return message
    attributes = event.data.get("attributes")
    attrs = attributes if isinstance(attributes, dict) else {}
    text = next((fields[k] for k in MESSAGE_KEYS if isinstance(fields.get(k), str)), "")
    prefix = [str(v) for v in (attrs.get("event"), attrs.get("error_code")) if v]
    combined = " ".join([*prefix, text]).strip()
    return combined or None


def template_id(template: str) -> str:
    return hashlib.sha256(template.encode("utf-8")).hexdigest()[:16]


def make_miner() -> TemplateMiner:
    config = TemplateMinerConfig()
    config.profiling_enabled = False
    config.drain_sim_th = 0.4
    config.drain_depth = 4
    config.masking_instructions = [MaskingInstruction(pattern, mask) for pattern, mask in MASKS]
    return TemplateMiner(config=config)


class NewErrorTypes:
    def __init__(
        self,
        config: AnomalySettings,
        conditions: Conditions,
    ) -> None:
        self._config = config
        self._conditions = conditions
        self._miners: dict[tuple[str, str, str], TemplateMiner] = {}
        # A Drain cluster's first template id, so it stays one error type as it generalises.
        self._cluster_ids: dict[tuple[str, str, str, int], str] = {}
        self.templates: dict[TemplateKey, TemplateRecord] = {}
        # Each component's template keys in the order they were learned.
        self._by_component: dict[tuple[str, str, str], list[TemplateKey]] = {}
        self.hourly: dict[HourKey, HourCount] = {}
        # When Aegis first saw each environment's errors: where its quiet start counts from.
        self._started: dict[tuple[str, str], datetime] = {}
        self._overrides = AppOverrides()
        self._muted: set[TemplateKey] = set()

    def set_muted(self, keys: set[TemplateKey]) -> None:
        """The patterns people muted: never raised again until unmuted."""
        self._muted = set(keys)

    def set_overrides(self, overrides: AppOverrides) -> None:
        """Per-application quiet start and lines an Admin set; the rest use the server's."""
        self._overrides = overrides

    def _setting(self, product: str, environment: str, key: str, default: int) -> int:
        found = self._overrides.find(product, environment, key)
        return default if found is None else found

    def _quiet(self, product: str, environment: str) -> timedelta:
        hours = self._setting(
            product,
            environment,
            "new_error_quiet_hours",
            int(self._config.new_error_quiet.total_seconds() // 3600),
        )
        return timedelta(hours=hours)

    def _min_lines(self, product: str, environment: str) -> int:
        return self._setting(
            product, environment, "new_error_min_lines", self._config.new_error_min_lines
        )

    def _seen(self, product: str, environment: str, at: datetime) -> datetime:
        """The environment's first error, counting `at`."""
        key = (product, environment)
        started = self._started.get(key)
        if started is None or at < started:
            self._started[key] = started = at
        return started

    def load(self, key: TemplateKey, record: TemplateRecord) -> None:
        """Remember a template seen before (from the database), and teach the miner its shape."""
        record.dirty = False
        self._remember(key, record)
        self._seen(key[0], key[1], record.first_seen)

    def observe(self, event: SignalEvent) -> list[Candidate]:
        if event.level not in ERROR_LEVELS:
            return []
        message = template_text(event)
        if message is None:
            return []
        product, environment = event.product, event.environment
        component = event.component_instance_id or "unknown"
        result = self._miner(product, environment, component).add_log_message(message)
        cluster = (product, environment, component, result["cluster_id"])
        tid = self._cluster_ids.setdefault(cluster, template_id(result["template_mined"]))
        key: TemplateKey = (product, environment, component, tid)
        record = self.templates.get(key)
        if record is None:
            record = TemplateRecord(result["template_mined"], event.time, event.time, 0)
            self._by_component.setdefault(key[:3], []).append(key)
            self.templates[key] = record
        line = evidence_line(event)
        record.last_seen = max(record.last_seen, event.time)
        record.count += 1
        record.dirty = True
        record.recent.append(line)
        hour = self.hourly.setdefault((*key, hour_of(event.time)), HourCount(record.template))
        hour.template, hour.count, hour.dirty = record.template, hour.count + 1, True
        started = self._seen(product, environment, record.first_seen)

        if event.level not in RAISED_LEVELS or key in self._muted:
            return []
        if record.first_seen - started < self._quiet(product, environment):
            return []  # learned during the quiet start: the environment's usual errors
        if event.time - record.first_seen >= self._config.new_error_lookback:
            return []
        if record.count < self._min_lines(product, environment):
            return []
        candidate = self._conditions.hold(
            "new_error_type",
            product=product,
            environment=environment,
            component=component,
            key=tid,
            at=event.time,
            evidence=[line] if record.raised else list(record.recent),
            details={"template": record.template, "template_id": tid, "lines": record.count},
        )
        record.raised = True
        return [candidate] if candidate else []

    def dirty(self) -> list[tuple[TemplateKey, TemplateRecord]]:
        return [(key, record) for key, record in self.templates.items() if record.dirty]

    def dirty_hours(self) -> list[tuple[HourKey, HourCount]]:
        return [(key, count) for key, count in self.hourly.items() if count.dirty]

    def forget_hours_before(self, moment: datetime) -> None:
        """Drop saved counts of hours that ended before `moment`: lines arriving that late are
        rare, and would only start a fresh, smaller count that the save never lowers."""
        cutoff = hour_of(moment) - timedelta(hours=1)
        for key in [k for k, c in self.hourly.items() if k[4] < cutoff and not c.dirty]:
            del self.hourly[key]

    def _remember(self, key: TemplateKey, record: TemplateRecord) -> None:
        product, environment, component, tid = key
        if key not in self.templates:
            self._by_component.setdefault((product, environment, component), []).append(key)
        self.templates[key] = record
        result = self._miner(product, environment, component).add_log_message(record.template)
        self._cluster_ids.setdefault((product, environment, component, result["cluster_id"]), tid)

    def _miner(self, product: str, environment: str, component: str) -> TemplateMiner:
        key = (product, environment, component)
        miner = self._miners.get(key)
        if miner is None:
            miner = self._miners[key] = make_miner()
        return miner
