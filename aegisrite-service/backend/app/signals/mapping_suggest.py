"""Draft an application's log mapping from a sample of its own lines (Catalog, Log mapping,
Suggest from Loki).

Code does the work. It reads each line's format (JSON, logfmt or plain text) and tries every
stream label, JSON key and logfmt key whose name says level, component, entity or request id, plus
a few regexes for plain text. It checks the values each one gives: a level must read as a level, a
request id must look like an id and differ from line to line, a component must repeat. It keeps
the sources that fill the most lines. Then it runs the draft over the sample through
`SignalMapping.apply`, exactly as ingest does, and reports how many lines each field is filled on,
with a few lines parsed.

A model is asked only about what code left empty or thin (plain-text logs that need a regex, and
the entity, which is the application's own idea), once, on a few lines. Its answer is checked in
code: it must make a valid mapping, its regexes short and without nested repeats, and a field it
changes is kept only when that fills more of the sample than code's draft did. Nothing is saved
here: an Admin reviews the draft and saves it with a reason (PUT log-mapping).

The lines given here must already be redacted, as ingest redacts them before mapping.
"""

import json
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from aegis_connector.events import EventFactory, InstanceIdentity, SignalEvent
from pydantic import ValidationError

from app.signals.mapping import LEVELS, SignalMapping

FIELDS = ("level", "component", "entity", "request_id")
Field = Literal["level", "component", "entity", "request_id"]
Kind = Literal["label", "json", "regex"]

# A field is "thin" below this share of lines filled, and the model is asked about it.
THIN = 0.8
# A source is worth keeping when it fills at least this share of lines no earlier source filled.
MIN_GAIN = 0.02
# What a model's change must add to a field's share of lines to be kept.
MODEL_MIN_GAIN = 0.05
MAX_SOURCES = 3
MAX_ATTRIBUTES = 8
MAX_REGEX_CHARS = 200
SAMPLE_LINES_SHOWN = 6
LINE_CHARS = 400
MODEL_LINES = 20

# Spellings applications use for the five levels. Pino's numbers are included: its `level` key
# is a number unless configured otherwise.
LEVEL_WORDS = {
    "trace": "debug",
    "debug": "debug",
    "dbg": "debug",
    "verbose": "debug",
    "fine": "debug",
    "finer": "debug",
    "finest": "debug",
    "info": "info",
    "information": "info",
    "informational": "info",
    "notice": "info",
    "inf": "info",
    "warn": "warn",
    "warning": "warn",
    "wrn": "warn",
    "error": "error",
    "err": "error",
    "eror": "error",
    "severe": "error",
    "fatal": "fatal",
    "critical": "fatal",
    "crit": "fatal",
    "panic": "fatal",
    "dpanic": "fatal",
    "emerg": "fatal",
    "emergency": "fatal",
    "alert": "fatal",
    "ftl": "fatal",
    "10": "debug",
    "20": "debug",
    "30": "info",
    "40": "warn",
    "50": "error",
    "60": "fatal",
}

# Key names, compared without case or punctuation, best first.
NAMES: dict[str, tuple[str, ...]] = {
    "level": ("level", "severity", "lvl", "loglevel", "levelname", "severitytext", "detectedlevel"),
    "component": (
        "component",
        "service",
        "servicename",
        "app",
        "application",
        "appname",
        "logger",
        "loggername",
        "module",
        "container",
        "containername",
        "job",
    ),
    # A job or task run's id ties its lines together as a request id does.
    "request_id": (
        "requestid",
        "reqid",
        "xrequestid",
        "correlationid",
        "xcorrelationid",
        "traceid",
        "taskid",
        "jobid",
        "runid",
    ),
    "entity": (
        "entityid",
        "entity",
        "table",
        "tablename",
        "orderid",
        "accountid",
        "jobname",
        "taskname",
        "documentid",
        "invoiceid",
        "batchid",
        "filename",
    ),
    # An HTTP response status (SignalMapping.error_statuses makes 5xx lines errors). Suggested
    # beside the four fields, never in their reports or the model's schema.
    "status": (
        "status",
        "statuscode",
        "httpstatus",
        "httpstatuscode",
        "responsestatus",
        "responsestatuscode",
        "resstatuscode",
    ),
}
# Serilog's compact format names the level "@l"; plain "l" is too vague to trust.
EXACT_NAMES = {"@l": "level"}
# Names that are a field's, so never an attribute too. A `status` that isn't an HTTP status
# ("FAILED") stays an attribute rules can match on.
FIELD_NAMES = frozenset(
    name for field, names in NAMES.items() if field != "status" for name in names
)

# Keys that are never worth keeping as attributes: the message itself, times, places in code.
NOT_ATTRIBUTES = frozenset(
    {
        "msg",
        "message",
        "time",
        "timestamp",
        "ts",
        "t",
        "datetime",
        "date",
        "mt",
        "m",
        "x",
        "caller",
        "stack",
        "stacktrace",
        "exception",
        "line",
        "lineno",
        "file",
        "func",
        "function",
        "pid",
        "thread",
        "threadname",
        "threadid",
        "hostname",
        "host",
        "pod",
        "podname",
        "namespace",
        "stream",
        "filename",
        "instance",
        "node",
        "nodename",
        "spanid",
        "parentspanid",
        "parentid",
    }
)
# Attribute names rules usually match on, best first.
ATTRIBUTE_NAMES = (
    "event",
    "eventtype",
    "eventname",
    "errorcode",
    "code",
    "status",
    "statuscode",
    "httpstatus",
    "method",
    "httpmethod",
    "route",
    "endpoint",
    "operation",
    "action",
    "job",
    "task",
    "type",
    "category",
)

# Regexes tried on every line, for nested JSON and plain text. Each keeps its value in the named
# group `value`.
PLAIN_REGEXES: dict[str, tuple[str, ...]] = {
    "level": (
        r'"(?:level|severity|lvl)"\s*:\s*"(?P<value>[A-Za-z]+)"',
        r"\[(?P<value>(?i:trace|debug|info|notice|warn|warning|error|err|fatal|critical))\]",
        r"\b(?P<value>TRACE|DEBUG|INFO|NOTICE|WARN|WARNING|ERROR|SEVERE|FATAL|CRITICAL)\b",
    ),
    "component": (),
    "request_id": (
        r"(?i)\b(?:x-)?(?:request|req|correlation|trace)[_-]?id[\"']?\s*[=:]\s*[\"']?"
        r"(?P<value>[A-Za-z0-9][A-Za-z0-9._:-]{5,127})",
    ),
    "entity": (),
    # An access log line: the status after the quoted request ("GET /x HTTP/1.1" 404 512).
    "status": (r'HTTP/[0-9.]+" (?P<value>[1-5][0-9][0-9]) ',),
}

_LOGFMT = re.compile(r'(?:^|\s)([A-Za-z_@][\w.@-]{0,63})=("(?:[^"\\]|\\.)*"|[^\s"]+)')
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\-]{5,127}$")
_RANDOM_ID = re.compile(r"^[0-9a-fA-F-]{16,}$")
# A group that repeats and is itself repeated: (a+)+, (\w*)* ... the shapes that backtrack forever.
_NESTED_REPEAT = re.compile(r"\((?:[^()\\]|\\.)*[+*}](?:[^()\\]|\\.)*\)[+*{]")
_BACKREF = re.compile(r"\\[1-9]|\(\?P=")


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _snake(name: str) -> str:
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name.lstrip("@"))
    return re.sub(r"[^a-z0-9]+", "_", spaced.lower()).strip("_") or "value"


def _scalar(value: object) -> str | None:
    """A field's value as ingest reads it (app.signals.mapping._text): text and numbers only."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str | int | float):
        text = str(value).strip()
        return text or None
    return None


def fold_level(value: str) -> str | None:
    """One of LEVELS for a level as an application spells it, or None."""
    word = value.strip().lower()
    return word if word in LEVELS else LEVEL_WORDS.get(word)


# --- the sample ---


@dataclass(frozen=True)
class SampleLine:
    """One log line as Loki gave it (already redacted): its stream labels and its text."""

    labels: Mapping[str, str]
    text: str


@dataclass
class _Parsed:
    line: SampleLine
    format: Literal["json", "logfmt", "plain"]
    keys: dict[str, str]  # a JSON object's top-level keys, or logfmt's keys, with their values


def _parse(line: SampleLine) -> _Parsed:
    stripped = line.text.lstrip()
    if stripped.startswith("{"):
        try:
            value = json.loads(line.text)
        except ValueError:
            value = None
        if isinstance(value, dict):
            fields = {str(k): text for k, v in value.items() if (text := _scalar(v)) is not None}
            return _Parsed(line, "json", fields)
    pairs = _LOGFMT.findall(line.text)
    if len(pairs) >= 2:
        keys: dict[str, str] = {}
        for key, raw in pairs:
            keys.setdefault(key, raw[1:-1] if raw.startswith('"') else raw)
        return _Parsed(line, "logfmt", keys)
    return _Parsed(line, "plain", {})


def logfmt_regex(key: str) -> str:
    """The regex that reads `key=value` (or `key="value"`) out of a logfmt line."""
    return rf'(?:^|\s){re.escape(key)}="?(?P<value>[^"\s]+)'


# --- candidates ---


@dataclass(frozen=True)
class Candidate:
    kind: Kind
    key: str  # the label or JSON key, or the regex
    name: str  # the key's own name, for reports (for a logfmt regex, the logfmt key)

    def describe(self) -> str:
        if self.kind == "label":
            return f"stream label {self.key}"
        if self.kind == "json":
            return f"JSON key {self.key}"
        return f"logfmt key {self.name}" if self.name else f"regex {self.key}"


def _values(candidate: Candidate, parsed: Sequence[_Parsed]) -> list[str | None]:
    if candidate.kind == "label":
        return [_scalar(p.line.labels.get(candidate.key)) for p in parsed]
    if candidate.kind == "json":
        return [p.keys.get(candidate.key) if p.format == "json" else None for p in parsed]
    pattern = re.compile(candidate.key)
    found: list[str | None] = []
    for p in parsed:
        match = pattern.search(p.line.text)
        found.append(_scalar(match.group("value")) if match else None)
    return found


def judge(name: str, values: Sequence[str]) -> str | None:
    """Why these values can't be the field `name` (a plain sentence), or None when they can."""
    if not values:
        return "it is never set"
    distinct = set(values)
    if name == "level":
        known = sum(1 for v in values if fold_level(v) is not None)
        if known < 0.9 * len(values) or len(distinct) > 15:
            return "its values don't read as log levels"
        return None
    if name == "component":
        if any(len(v) > 80 for v in distinct):
            return "its values are too long to name a part of the application"
        if len(distinct) > max(30, len(values) // 5):
            return "it has a different value on almost every line"
        return None
    if name == "request_id":
        if sum(1 for v in values if _ID.match(v)) < 0.9 * len(values):
            return "its values don't look like ids"
        # The lines of one request share its id, so ids repeat; but a handful of values that
        # repeat across the whole sample name something else (a host, a component).
        if len(values) >= 10 and len(distinct) < max(3, len(values) // 50):
            return "its values repeat too often for a request id"
        return None
    if name == "status":
        if sum(1 for v in values if v.isdigit() and 100 <= int(v) <= 599) < 0.9 * len(values):
            return "its values aren't HTTP statuses"
        return None
    if name == "entity":
        if any(len(v) > 128 for v in distinct):
            return "its values are too long"
        if len(values) >= 10 and len(distinct) < 2:
            return "it has the same value on every line"
        return None
    return None


def _candidates_for(name: str, parsed: Sequence[_Parsed]) -> list[tuple[int, Candidate]]:
    """Every source whose name says `name`, with its rank in NAMES (lower is better)."""
    wanted = NAMES[name]

    def rank(key: str) -> int | None:
        if EXACT_NAMES.get(key) == name:
            return 0
        normal = _norm(key)
        return wanted.index(normal) if normal in wanted else None

    found: dict[Candidate, int] = {}
    labels = {k for p in parsed for k in p.line.labels}
    for key in labels:
        if (r := rank(key)) is not None:
            found[Candidate("label", key, key)] = r
    for p in parsed:
        for key in p.keys:
            if (r := rank(key)) is None:
                continue
            if p.format == "json":
                found.setdefault(Candidate("json", key, key), r)
            else:
                found.setdefault(Candidate("regex", logfmt_regex(key), key), r)
    for i, regex in enumerate(PLAIN_REGEXES[name]):
        found.setdefault(Candidate("regex", regex, ""), len(wanted) + i)
    return [(r, c) for c, r in found.items()]


@dataclass(frozen=True)
class _Scored:
    candidate: Candidate
    rank: int
    filled: set[int]
    values: list[str]
    problem: str | None


def _score(name: str, parsed: Sequence[_Parsed]) -> list[_Scored]:
    scored = []
    for rank, candidate in _candidates_for(name, parsed):
        per_line = _values(candidate, parsed)
        filled = {i for i, v in enumerate(per_line) if v is not None}
        values = [v for v in per_line if v is not None]
        scored.append(_Scored(candidate, rank, filled, values, judge(name, values)))
    # The better name first, so it wins on the lines it is set on (a `component` label over a
    # `service_name` that says "unknown_service" where nothing was set); the others then fill the
    # lines it leaves. Between equal names, the most lines, then a label (free) before a key.
    order = {"label": 0, "json": 1, "regex": 2}
    scored.sort(key=lambda s: (s.rank, -len(s.filled), order[s.candidate.kind], s.candidate.key))
    return scored


def _choose(name: str, parsed: Sequence[_Parsed]) -> tuple[list[Candidate], list[str]]:
    """The sources for one field, and why the likely-looking ones left out were left out."""
    total = len(parsed)
    chosen: list[Candidate] = []
    covered: set[int] = set()
    passed_over: list[str] = []
    for s in _score(name, parsed):
        if s.problem is not None:
            if s.filled and s.candidate.kind != "regex":
                passed_over.append(f"{s.candidate.describe()}: {s.problem}")
            continue
        gain = len(s.filled - covered)
        if not gain or (chosen and gain < MIN_GAIN * total):
            continue
        if s.candidate.kind == "regex" and any(c.kind == "regex" for c in chosen):
            continue  # a field has one regex
        chosen.append(s.candidate)
        covered |= s.filled
        if len(chosen) == MAX_SOURCES:
            break
    return chosen, passed_over


def source_body(sources: Iterable[Candidate]) -> dict[str, Any]:
    """Sources as a mapping's field: labels first, then JSON keys, then the regex, the order
    SignalMapping reads them in."""
    body: dict[str, Any] = {}
    sources = list(sources)
    if labels := [c.key for c in sources if c.kind == "label"]:
        body["labels"] = labels
    if keys := [c.key for c in sources if c.kind == "json"]:
        body["json"] = keys
    if regex := next((c.key for c in sources if c.kind == "regex"), None):
        body["regex"] = regex
    return body


def _attributes(
    parsed: Sequence[_Parsed], used: set[str]
) -> dict[str, tuple[Candidate, float, list[str]]]:
    """Keys worth keeping for rules to match on: set on a good share of lines, with a handful of
    distinct, short values (an event name, an error code, a status)."""
    total = len(parsed)
    seen: dict[Candidate, list[str]] = {}
    for p in parsed:
        for key, value in p.line.labels.items():
            seen.setdefault(Candidate("label", key, key), []).append(value)
        for key, value in p.keys.items():
            kind: Kind = "json" if p.format == "json" else "regex"
            candidate = Candidate(kind, key if kind == "json" else logfmt_regex(key), key)
            seen.setdefault(candidate, []).append(value)
    ranked: list[tuple[int, float, Candidate, list[str]]] = []
    for candidate, values in seen.items():
        normal = _norm(candidate.name)
        if candidate.name in used or normal in NOT_ATTRIBUTES or normal in FIELD_NAMES:
            continue
        distinct = set(values)
        share = len(values) / total
        if share < 0.1 or not 2 <= len(distinct) <= 50 or any(len(v) > 64 for v in distinct):
            continue
        if sum(1 for v in distinct if _RANDOM_ID.match(v)) >= 0.9 * len(distinct):
            continue  # span ids, hashes: no rule matches on those
        preferred = ATTRIBUTE_NAMES.index(normal) if normal in ATTRIBUTE_NAMES else 99
        ranked.append((preferred, -share, candidate, sorted(distinct)[:5]))
    ranked.sort(key=lambda r: (r[0], r[1], r[2].name))
    attributes: dict[str, tuple[Candidate, float, list[str]]] = {}
    for _, minus_share, candidate, examples in ranked:
        name = _snake(candidate.name)
        if name in attributes:
            continue
        attributes[name] = (candidate, -minus_share, examples)
        if len(attributes) == MAX_ATTRIBUTES:
            break
    return attributes


def _levels(values: Iterable[str]) -> tuple[dict[str, str], list[str]]:
    """The `levels` table for the spellings seen, and the spellings no level was found for."""
    table: dict[str, str] = {}
    unknown: set[str] = set()
    for value in values:
        word = value.strip().lower()
        if word in LEVELS:
            continue
        if (level := LEVEL_WORDS.get(word)) is not None:
            table[word] = level
        else:
            unknown.add(value.strip())
    return dict(sorted(table.items())), sorted(unknown)


# --- the draft, run over the sample ---


@dataclass(frozen=True)
class FieldReport:
    field: str
    filled: float  # the share of the sample's lines this field gets a value on
    sources: list[str]
    examples: list[str]
    note: str | None = None
    by_model: bool = False


@dataclass(frozen=True)
class AttributeReport:
    name: str
    source: str
    filled: float
    examples: list[str]


@dataclass(frozen=True)
class ParsedLine:
    text: str
    labels: dict[str, str]
    level: str | None
    component: str | None
    entity: str | None
    request_id: str | None
    attributes: dict[str, Any]


@dataclass(frozen=True)
class Suggestion:
    body: dict[str, Any]  # the mapping, without `product`, as PUT log-mapping takes it
    lines: int
    formats: dict[str, int]
    fields: list[FieldReport]
    attributes: list[AttributeReport]
    unknown_levels: list[str]
    samples: list[ParsedLine]
    model: str  # not_asked | used | no_change | no_model | model_down | <why it failed>
    notes: list[str] = field(default_factory=list)


def _events(lines: Sequence[SampleLine], product: str, environment: str) -> list[SignalEvent]:
    factory = EventFactory(InstanceIdentity("mapping-suggest", product, environment))
    now = datetime.now(UTC)
    return [
        factory.log(time=now, key=f"{i}|{line.text}", message=line.text, labels=dict(line.labels))
        for i, line in enumerate(lines)
    ]


def run(mapping: SignalMapping, events: Sequence[SignalEvent]) -> list[SignalEvent]:
    return [mapping.apply(event) for event in events]


def _event_value(event: SignalEvent, name: str) -> str | None:
    if name == "level":
        return event.level
    if name == "component":
        return event.component_instance_id
    if name == "entity":
        return event.entity_id
    return event.request_id


def field_shares(applied: Sequence[SignalEvent]) -> dict[str, float]:
    total = len(applied) or 1
    return {
        name: sum(1 for e in applied if _event_value(e, name) is not None) / total
        for name in FIELDS
    }


def _field_values(applied: Sequence[SignalEvent], name: str) -> list[str]:
    return [v for e in applied if (v := _event_value(e, name)) is not None]


def _describe(body: Mapping[str, Any], name: str) -> list[str]:
    source = body.get("fields", {}).get(name, {})
    parts = [f"stream label {k}" for k in source.get("labels", [])]
    parts += [f"JSON key {k}" for k in source.get("json", [])]
    if source.get("regex"):
        parts.append(f"regex {source['regex']}")
    return parts


def _pick_samples(applied: Sequence[SignalEvent]) -> list[int]:
    """A few lines to show: the errors first, then one from each stream, then the rest."""
    picked: list[int] = []
    errors = [i for i, e in enumerate(applied) if e.level in ("error", "fatal")]
    picked += errors[:2]
    streams: set[str] = set()
    for i, e in enumerate(applied):
        stream = json.dumps(e.data.get("labels"), sort_keys=True)
        if stream not in streams and i not in picked:
            streams.add(stream)
            picked.append(i)
    picked += [i for i in range(len(applied)) if i not in picked]
    return picked[:SAMPLE_LINES_SHOWN]


def _shown(event: SignalEvent) -> ParsedLine:
    labels = event.data.get("labels")
    attributes = event.data.get("attributes")
    message = event.data.get("message")
    text = message if isinstance(message, str) else ""
    return ParsedLine(
        text=text if len(text) <= LINE_CHARS else f"{text[:LINE_CHARS]}…",
        labels={str(k): str(v) for k, v in labels.items()} if isinstance(labels, dict) else {},
        level=event.level,
        component=event.component_instance_id,
        entity=event.entity_id,
        request_id=event.request_id,
        attributes=dict(attributes) if isinstance(attributes, dict) else {},
    )


@dataclass
class Draft:
    """Code's draft and what it found along the way; `report` runs it over the sample."""

    product: str
    environment: str
    lines: list[SampleLine]
    body: dict[str, Any]
    formats: dict[str, int]
    attributes: dict[str, tuple[Candidate, float, list[str]]]
    passed_over: dict[str, list[str]]
    by_model: set[str] = field(default_factory=set)
    notes: list[str] = field(default_factory=list)
    _events: list[SignalEvent] | None = None

    @property
    def events(self) -> list[SignalEvent]:
        if self._events is None:
            self._events = _events(self.lines, self.product, self.environment)
        return self._events

    def mapping(self, body: Mapping[str, Any] | None = None) -> SignalMapping:
        return SignalMapping.model_validate({**(body or self.body), "product": self.product})

    def shares(self, body: Mapping[str, Any] | None = None) -> dict[str, float]:
        return field_shares(run(self.mapping(body), self.events))

    def report(self, model: str) -> Suggestion:
        applied = run(self.mapping(), self.events)
        shares = field_shares(applied)
        fields = []
        for name in FIELDS:
            values = _field_values(applied, name)
            note = None
            if not values:
                found = self.passed_over.get(name)
                note = "Not found in the sample" + (f" ({'; '.join(found)})" if found else "")
            elif name == "entity":
                note = "Check that it names what a line is about (a table, an order, a job)"
            elif name in self.by_model:
                note = "Suggested by the model: check it on a few lines"
            counted = Counter(values).most_common(5)
            fields.append(
                FieldReport(
                    field=name,
                    filled=round(shares[name], 3),
                    sources=_describe(self.body, name),
                    examples=[v for v, _ in counted],
                    note=note,
                    by_model=name in self.by_model,
                )
            )
        raw_levels = [v for line in self.lines if (v := self._raw_level(_parse(line))) is not None]
        known = self.body.get("levels", {})
        unknown = [v for v in _levels(raw_levels)[1] if v.lower() not in known]
        attributes = [
            AttributeReport(name, candidate.describe(), round(share, 3), examples)
            for name, (candidate, share, examples) in self.attributes.items()
        ]
        return Suggestion(
            body=self.body,
            lines=len(self.lines),
            formats=self.formats,
            fields=fields,
            attributes=attributes,
            unknown_levels=unknown,
            samples=[_shown(applied[i]) for i in _pick_samples(applied)],
            model=model,
            notes=self.notes,
        )

    def _raw_level(self, parsed: _Parsed) -> str | None:
        """The level as the line spells it, read with the draft's level sources."""
        source = self.body.get("fields", {}).get("level", {})
        for key in source.get("labels", []):
            if (value := _scalar(parsed.line.labels.get(key))) is not None:
                return value
        if parsed.format == "json":
            for key in source.get("json", []):
                if (value := parsed.keys.get(key)) is not None:
                    return value
        if source.get("regex") and (match := re.search(source["regex"], parsed.line.text)):
            return _scalar(match.group("value"))
        return None


def draft(lines: Sequence[SampleLine], product: str, environment: str) -> Draft:
    """Code's mapping for these lines: the best sources for each field, the level spellings, and
    the attributes worth keeping."""
    parsed = [_parse(line) for line in lines]
    formats: dict[str, int] = {str(k): v for k, v in Counter(p.format for p in parsed).items()}
    fields: dict[str, Any] = {}
    passed_over: dict[str, list[str]] = {}
    used: set[str] = set()
    level_values: list[str] = []
    for name in FIELDS:
        chosen, passed_over[name] = _choose(name, parsed)
        if not chosen:
            continue
        fields[name] = source_body(chosen)
        used |= {c.name for c in chosen if c.name}
        if name == "level":
            for c in chosen:
                level_values += [v for v in _values(c, parsed) if v is not None]
    chosen, passed_over["status"] = _choose("status", parsed)
    if chosen:
        fields["status"] = source_body(chosen)
        used |= {c.name for c in chosen if c.name}
    levels, _ = _levels(level_values)
    attributes = _attributes(parsed, used)
    body: dict[str, Any] = {"fields": fields}
    if attributes:
        body["attributes"] = {
            name: source_body([candidate]) for name, (candidate, _, _) in attributes.items()
        }
    if levels:
        body["levels"] = levels
    return Draft(product, environment, list(lines), body, formats, attributes, passed_over)


# --- the model, for what code left thin ---

TASK = "catalog.log_mapping_suggest"
PROMPT = "assistant/map_setup/log_mapping"
RETRY_PROMPT = "assistant/map_setup/log_mapping_retry"

_SOURCE_SCHEMA: dict[str, Any] = {
    "type": ["object", "null"],
    "additionalProperties": False,
    "required": ["labels", "json", "regex"],
    "properties": {
        "labels": {"type": "array", "items": {"type": "string", "maxLength": 64}, "maxItems": 3},
        "json": {"type": "array", "items": {"type": "string", "maxLength": 64}, "maxItems": 3},
        "regex": {"type": ["string", "null"], "maxLength": MAX_REGEX_CHARS},
    },
}
SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["fields", "levels", "note"],
    "properties": {
        "fields": {
            "type": "object",
            "additionalProperties": False,
            "required": list(FIELDS),
            "properties": dict.fromkeys(FIELDS, _SOURCE_SCHEMA),
        },
        "levels": {
            "type": "object",
            "additionalProperties": {"enum": list(LEVELS)},
            "maxProperties": 20,
        },
        "note": {"type": "string", "maxLength": 400},
    },
}


def thin_fields(shares: Mapping[str, float]) -> list[str]:
    """The fields worth asking the model about: level or component filled on too few lines, and
    an entity code found nothing for. A request id is often simply not logged, so it is asked
    about only when a level or component is too."""
    thin = [name for name in ("level", "component") if shares[name] < THIN]
    if shares["entity"] == 0:
        thin.append("entity")
    if thin and shares["request_id"] == 0:
        thin.append("request_id")
    return thin


def check_regex(regex: str) -> str | None:
    """Why a regex can't go in a mapping that runs on every line, or None."""
    if len(regex) > MAX_REGEX_CHARS:
        return f"a regex is longer than {MAX_REGEX_CHARS} characters"
    try:
        pattern = re.compile(regex)
    except re.error as exc:
        return f"the regex {regex!r} doesn't compile ({exc})"
    if "value" not in pattern.groupindex:
        return f"the regex {regex!r} has no named group 'value'"
    if _NESTED_REPEAT.search(regex) or _BACKREF.search(regex):
        return f"the regex {regex!r} has a repeated group inside a repeat, or a back-reference"
    return None


def merged_body(base: Mapping[str, Any], answer: Mapping[str, Any], name: str) -> dict[str, Any]:
    """`base` with the model's sources for one field added after code's own."""
    body: dict[str, Any] = json.loads(json.dumps(base))
    mine = body.setdefault("fields", {}).get(name, {})
    theirs = answer.get("fields", {}).get(name) or {}
    merged: dict[str, Any] = {}
    labels = [*mine.get("labels", []), *(k for k in theirs.get("labels", []) if k)]
    keys = [*mine.get("json", []), *(k for k in theirs.get("json", []) if k)]
    if labels:
        merged["labels"] = list(dict.fromkeys(labels))
    if keys:
        merged["json"] = list(dict.fromkeys(keys))
    if regex := theirs.get("regex") or mine.get("regex"):
        merged["regex"] = regex
    if merged:
        body["fields"][name] = merged
    return body


def validate_answer(answer: Any, draft_: Draft) -> str | None:
    """Why the model's answer can't be used (a sentence it can fix), or None."""
    if not isinstance(answer, dict) or not isinstance(answer.get("fields"), dict):
        return "the answer needs a `fields` object"
    for name in FIELDS:
        source = answer["fields"].get(name)
        if source and source.get("regex") and (problem := check_regex(source["regex"])):
            return f"{name}: {problem}"
    body = dict(draft_.body)
    for name in FIELDS:
        body = merged_body(body, answer, name)
    if answer.get("levels"):
        body["levels"] = {**answer["levels"], **body.get("levels", {})}
    try:
        draft_.mapping(body)
    except ValidationError as exc:
        error = exc.errors()[0]
        where = ".".join(str(part) for part in error["loc"])
        return f"the mapping it makes is invalid at {where}: {error['msg']}"
    return None


def adopt(draft_: Draft, answer: Mapping[str, Any]) -> list[str]:
    """Keep each field the model's answer fills on more of the sample, with values that pass the
    same checks as code's; returns the fields kept."""
    kept: list[str] = []
    for name in FIELDS:
        if not answer.get("fields", {}).get(name):
            continue
        before = draft_.shares()
        body = merged_body(draft_.body, answer, name)
        applied = run(draft_.mapping(body), draft_.events)
        after = field_shares(applied)
        if after[name] - before[name] < MODEL_MIN_GAIN:
            continue
        if name != "level" and judge(name, _field_values(applied, name)) is not None:
            continue
        draft_.body = body
        draft_.by_model.add(name)
        kept.append(name)
    levels = {
        str(k).lower(): v
        for k, v in (answer.get("levels") or {}).items()
        if v in LEVELS and str(k).lower() not in LEVELS
    }
    if levels:
        level_before = draft_.shares()["level"]
        body = {**draft_.body, "levels": {**levels, **draft_.body.get("levels", {})}}
        if draft_.shares(body)["level"] > level_before:
            draft_.body = body
            kept.append("levels")
    note = str(answer.get("note") or "").strip()
    if kept and note:
        draft_.notes.append(f"Model: {note}")
    return kept


def model_lines(draft_: Draft) -> list[SampleLine]:
    """A few lines for the model: those code's draft reads least of first, from every stream."""
    applied = run(draft_.mapping(), draft_.events)

    def missing(i: int) -> int:
        return sum(1 for name in FIELDS if _event_value(applied[i], name) is None)

    order = sorted(range(len(applied)), key=lambda i: -missing(i))
    picked: list[int] = []
    streams: set[str] = set()
    for i in order:
        stream = json.dumps(dict(draft_.lines[i].labels), sort_keys=True)
        if stream not in streams:
            streams.add(stream)
            picked.append(i)
    picked += [i for i in order if i not in picked]
    return [draft_.lines[i] for i in picked[:MODEL_LINES]]


def model_data(draft_: Draft, thin: Sequence[str]) -> str:
    """The data the model is shown: the draft, what each field fills, and a few lines."""
    shares = draft_.shares()
    lines = [
        json.dumps({"labels": dict(line.labels), "line": line.text[:LINE_CHARS]})
        for line in model_lines(draft_)
    ]
    return "\n".join(
        [
            f"Fields to improve: {', '.join(thin)}",
            "Code's draft mapping: " + json.dumps(draft_.body),
            "Share of sample lines each field is filled on: "
            + json.dumps({k: round(v, 2) for k, v in shares.items()}),
            "Sample lines (stream labels and text), one JSON object per line:",
            *lines,
        ]
    )
