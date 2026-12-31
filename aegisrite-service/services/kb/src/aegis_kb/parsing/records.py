"""Structured knowledge records and their parsers.

The Pydantic models here are the *source of truth* for the record contracts; the JSON Schemas
in ``schemas/knowledge/`` are generated from them (``scripts/export_schemas.py``) and a test
fails if the committed files drift (TRD P9: contracts first).

Every parser returns blocks laid out for its chunker (see ``aegis_kb.chunking``) and a
``payload`` dict of exact-match keys (rule_id, log_template_id, ...) that is copied onto each
chunk, so similar-incident matching (TRD 10.5) can filter on them.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from aegis_kb.domain import Block, BlockKind, ParsedDocument, RawDocument
from aegis_kb.errors import ParseError
from aegis_kb.parsing.base import decode_text


class _Record(BaseModel):
    model_config = ConfigDict(extra="ignore")  # producers may add fields; we only index known ones


class FixRecord(_Record):
    """One resolved incident's fix (BR-COD-12). Becomes exactly one chunk."""

    fix_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    product: str | None = None
    rule_id: str | None = None
    log_template_id: str | None = None
    entity_id: str | None = None
    component: str | None = None
    error_text: str | None = Field(default=None, description="redacted error text, used for similarity")
    root_cause: str = Field(min_length=1)
    resolution: str = Field(min_length=1)
    resolution_type: Literal["action", "code_fix", "manual"]
    ticket: str | None = None
    mr: str | None = None
    files_changed: list[str] = Field(default_factory=list)
    reviewer: str | None = None
    opened_at: datetime | None = None
    resolved_at: datetime | None = None
    time_to_fix_minutes: int | None = Field(default=None, ge=0)
    verification_outcome: Literal["verified", "reopened", "unverified"] | None = None


class IncidentRecord(_Record):
    """A resolved incident's story; chunked per section."""

    incident_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    rule_id: str | None = None
    entity_id: str | None = None
    component: str | None = None
    severity: str | None = None
    opened_at: datetime | None = None
    resolved_at: datetime | None = None
    summary: str = Field(min_length=1)
    diagnosis: str | None = None
    actions: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class _Strict(BaseModel):
    # Rule definitions are refused on a typo rather than silently ignored.
    model_config = ConfigDict(extra="forbid")


class DetectionMatch(_Strict):
    """What a log line must show for a fault's rule to count it. Every condition given must hold."""

    labels: dict[str, str | list[str]] = Field(
        default_factory=dict, description="Stream labels or mapped attributes, e.g. error_code"
    )
    level: list[str] = Field(default_factory=list, description="debug, info, warn, error or fatal")
    component: list[str] = Field(default_factory=list)
    message_regex: str | None = Field(default=None, description="Searched in the line's text")

    @model_validator(mode="after")
    def _has_a_condition(self) -> DetectionMatch:
        if not (self.labels or self.level or self.component or self.message_regex):
            raise ValueError("a detection match needs at least one condition")
        return self


class DetectionThreshold(_Strict):
    count: int = Field(ge=1)
    within_seconds: int = Field(ge=1)


class CatalogDetection(_Strict):
    """How the platform recognises a fault in a product's logs (Aegis decision G5): the rule's
    conditions, which entity it fired on, and how often before it is a full match."""

    enabled: bool = True
    grouping_window_seconds: int = Field(ge=60)
    match: DetectionMatch
    entity: str = Field(
        min_length=1, description="entity_id, a label or attribute name, or a named regex group"
    )
    threshold: DetectionThreshold = Field(
        default_factory=lambda: DetectionThreshold(count=1, within_seconds=60)
    )
    partial_after: int | None = Field(
        default=None, ge=1, description="Matching lines below the threshold that raise a partial match"
    )


class CatalogAction(_Strict):
    """The action a fault's rule proposes, and how its parameters are filled from the incident."""

    code: str = Field(pattern=r"^A[0-9]{2,3}$")
    parameters: dict[str, str] = Field(default_factory=dict)


class CatalogItem(_Record):
    """A rule, action, detector or Component Vault entry (one chunk per item)."""

    kind: Literal["rule", "action", "detector", "vault_item", "fault"]
    item_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    description: str | None = None
    component: str | None = None
    tier: str | None = None
    severity: str | None = None
    source: str | None = None
    usual_fix: str | None = None
    notes: str | None = None
    attributes: dict[str, str | int | float | bool] = Field(default_factory=dict)
    # A fault with a detection block is a rule the platform detects (G5); the backend builds its
    # rule catalog from these.
    action: CatalogAction | None = None
    # An ordered fix of several steps, under one approval (Aegis decision G22), e.g. remove the
    # leftover data model, then an initial load. A fault gives `action` or `action_plan`.
    action_plan: list[CatalogAction] | None = Field(default=None, min_length=1)
    detection: CatalogDetection | None = None

    @model_validator(mode="after")
    def _one_way_to_say_the_fix(self) -> CatalogItem:
        if self.action is not None and self.action_plan is not None:
            raise ValueError("give either action or action_plan, not both")
        return self


class LogTemplateRecord(_Record):
    """A Drain log template with a few example lines (one chunk per template)."""

    template_id: str = Field(min_length=1)
    template: str = Field(min_length=1)
    level: str | None = None
    occurrences: int | None = Field(default=None, ge=0)
    rule_id: str | None = None
    component: str | None = None
    examples: list[str] = Field(default_factory=list)


RECORD_MODELS: dict[str, type[BaseModel]] = {
    "fix_record": FixRecord,
    "incident_record": IncidentRecord,
    "catalog_item": CatalogItem,
    "log_template": LogTemplateRecord,
}

_MAX_EXAMPLES = 5
_MAX_EXAMPLE_CHARS = 400


def _load(raw: RawDocument, model: type[_Record]) -> Any:
    try:
        data = json.loads(decode_text(raw.content))
        return model.model_validate(data)
    except json.JSONDecodeError as exc:
        raise ParseError(f"invalid JSON: {exc.msg}") from exc
    except ValidationError as exc:
        first = exc.errors()[0]
        raise ParseError(
            f"invalid {model.__name__}: {'.'.join(str(p) for p in first['loc'])}: {first['msg']}"
        ) from exc


def _kv(pairs: list[tuple[str, Any]]) -> str:
    lines = []
    for k, v in pairs:
        if v is None or v == "" or v == []:
            continue
        if isinstance(v, list):
            v = ", ".join(str(x) for x in v)
        elif isinstance(v, datetime):
            v = v.isoformat()
        lines.append(f"{k}: {v}")
    return "\n".join(lines)


def _compact(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if v not in (None, "", [])}


def _head(text: str) -> Block:
    return Block(kind=BlockKind.PARAGRAPH, text=text)


def _section(name: str, text: str | None, level: int = 2) -> list[Block]:
    if not text or not text.strip():
        return []
    return [
        Block(kind=BlockKind.HEADING, text=name, level=level),
        Block(kind=BlockKind.PARAGRAPH, text=text.strip()),
    ]


class FixRecordParser:
    def parse(self, raw: RawDocument) -> ParsedDocument:
        r: FixRecord = _load(raw, FixRecord)
        header = _kv(
            [
                ("fix", r.fix_id),
                ("product", r.product),
                ("rule", r.rule_id),
                ("log template", r.log_template_id),
                ("entity", r.entity_id),
                ("component", r.component),
                ("resolution type", r.resolution_type),
                ("verification", r.verification_outcome),
                ("ticket", r.ticket),
                ("merge request", r.mr),
                ("files changed", r.files_changed),
                ("reviewer", r.reviewer),
                ("resolved", r.resolved_at),
                ("time to fix (min)", r.time_to_fix_minutes),
            ]
        )
        blocks = [
            _head(header),
            *_section("Error", r.error_text),
            *_section("Root cause", r.root_cause),
            *_section("Resolution", r.resolution),
        ]
        payload = _compact(
            {
                "rule_id": r.rule_id,
                "log_template_id": r.log_template_id,
                "entity_id": r.entity_id,
                "component": r.component,
                "resolution_type": r.resolution_type,
                "verification_outcome": r.verification_outcome,
                "ticket": r.ticket,
                "mr": r.mr,
                "files_changed": r.files_changed,
                "resolved_at": r.resolved_at.isoformat() if r.resolved_at else None,
            }
        )
        return ParsedDocument(
            title=raw.title or r.title, blocks=blocks, metadata={"header_blocks": 1, "payload": payload}
        )


class IncidentRecordParser:
    def parse(self, raw: RawDocument) -> ParsedDocument:
        r: IncidentRecord = _load(raw, IncidentRecord)
        header = _kv(
            [
                ("incident", r.incident_id),
                ("rule", r.rule_id),
                ("entity", r.entity_id),
                ("component", r.component),
                ("severity", r.severity),
                ("resolved", r.resolved_at),
            ]
        )
        blocks = [
            _head(header),
            *_section("Summary", r.summary),
            *_section("Diagnosis", r.diagnosis),
            *_section("Actions", "\n".join(f"- {a}" for a in r.actions)),
            *_section("Notes", "\n".join(f"- {n}" for n in r.notes)),
        ]
        payload = _compact(
            {
                "rule_id": r.rule_id,
                "entity_id": r.entity_id,
                "component": r.component,
                "incident_id": r.incident_id,
            }
        )
        return ParsedDocument(title=raw.title or r.title, blocks=blocks, metadata={"payload": payload})


class CatalogItemParser:
    def parse(self, raw: RawDocument) -> ParsedDocument:
        r: CatalogItem = _load(raw, CatalogItem)
        header = _kv(
            [
                (r.kind, r.item_id),
                ("title", r.title),
                ("component", r.component),
                ("tier", r.tier),
                ("severity", r.severity),
                ("source", r.source),
                ("action", r.action.code if r.action else None),
                ("action plan", " then ".join(a.code for a in r.action_plan) if r.action_plan else None),
                *r.attributes.items(),
            ]
        )
        blocks = [
            _head(header),
            *_section("Description", r.description),
            *_section("Standard fix", r.usual_fix),
            *_section("How it is detected", _detection_text(r.detection)),
            *_section("Notes", r.notes),
        ]
        payload = _compact(
            {"catalog_kind": r.kind, "item_id": r.item_id, "component": r.component, "tier": r.tier}
        )
        if r.kind in ("rule", "fault"):
            payload["rule_id"] = r.item_id
        return ParsedDocument(
            title=raw.title or f"{r.item_id} {r.title}",
            blocks=blocks,
            metadata={"header_blocks": 1, "payload": payload},
        )


def _detection_text(detection: CatalogDetection | None) -> str | None:
    """A fault's detection block in words, so retrieval and the Detection agent can use it."""
    if detection is None:
        return None
    m = detection.match
    parts: list[str] = []
    for name, value in m.labels.items():
        values = value if isinstance(value, list) else [value]
        parts.append(f"{name} is {' or '.join(values)}")
    if m.level:
        parts.append(f"level is {' or '.join(m.level)}")
    if m.component:
        parts.append(f"component is {' or '.join(m.component)}")
    if m.message_regex:
        parts.append(f"the line matches /{m.message_regex}/")
    t = detection.threshold
    text = (
        f"A line counts when {'; '.join(parts)}. The entity is taken from {detection.entity}. "
        f"{t.count} such line(s) within {t.within_seconds} s on one entity is a match; repeats "
        f"group into one incident for {detection.grouping_window_seconds} s."
    )
    if not detection.enabled:
        text += " Detection is switched off for this fault."
    return text


class LogTemplateParser:
    def parse(self, raw: RawDocument) -> ParsedDocument:
        r: LogTemplateRecord = _load(raw, LogTemplateRecord)
        header = _kv(
            [
                ("log template", r.template_id),
                ("level", r.level),
                ("occurrences", r.occurrences),
                ("rule", r.rule_id),
                ("component", r.component),
            ]
        )
        examples = [e[:_MAX_EXAMPLE_CHARS] for e in r.examples[:_MAX_EXAMPLES]]
        blocks = [
            _head(header),
            Block(kind=BlockKind.CODE, text=f"```\n{r.template}\n```"),
            *_section("Examples", "\n".join(examples)),
        ]
        payload = _compact({"log_template_id": r.template_id, "rule_id": r.rule_id, "component": r.component})
        return ParsedDocument(
            title=raw.title or f"Log template {r.template_id}",
            blocks=blocks,
            metadata={"header_blocks": 1, "payload": payload},
        )


# --------------------------------------------------------------------------------------------
# Jira (REST v2/v3 issue JSON)
# --------------------------------------------------------------------------------------------


def adf_to_text(node: Any) -> str:
    """Atlassian Document Format to plain text (paragraphs, lists, code blocks)."""
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "\n".join(t for t in (adf_to_text(n) for n in node) if t)
    if not isinstance(node, dict):
        return ""
    kind = node.get("type")
    if kind == "text":
        return str(node.get("text", ""))
    if kind == "hardBreak":
        return "\n"
    children = node.get("content") or []
    inner = "".join(
        adf_to_text(c)
        if c.get("type") in ("text", "hardBreak", "mention", "emoji", "inlineCard")
        else adf_to_text(c) + "\n"
        for c in children
        if isinstance(c, dict)
    )
    if kind in ("bulletList", "orderedList"):
        return "\n".join(f"- {adf_to_text(li).strip()}" for li in children)
    if kind == "codeBlock":
        return f"```\n{inner.strip()}\n```"
    if kind == "mention":
        return str((node.get("attrs") or {}).get("text", ""))
    return inner.strip("\n")


class JiraParser:
    def parse(self, raw: RawDocument) -> ParsedDocument:
        try:
            data = json.loads(decode_text(raw.content))
        except json.JSONDecodeError as exc:
            raise ParseError(f"invalid JSON: {exc.msg}") from exc
        if not isinstance(data, dict) or "key" not in data or not isinstance(data.get("fields"), dict):
            raise ParseError("not a Jira issue (expected key and fields)")
        f = data["fields"]
        key = str(data["key"])
        summary = str(f.get("summary") or "").strip()
        meta_line = _kv(
            [
                ("status", (f.get("status") or {}).get("name")),
                ("type", (f.get("issuetype") or {}).get("name")),
                ("labels", f.get("labels") or []),
                ("components", [c.get("name") for c in f.get("components") or [] if isinstance(c, dict)]),
            ]
        )
        blocks = [Block(kind=BlockKind.HEADING, text=f"{key}: {summary}".strip(": "), level=1)]
        if meta_line:
            blocks.append(_head(meta_line))
        description = adf_to_text(f.get("description")).strip()
        if description:
            blocks.append(Block(kind=BlockKind.PARAGRAPH, text=description))
        comments = (f.get("comment") or {}).get("comments") or []
        rendered = []
        for c in comments:
            if not isinstance(c, dict):
                continue
            body = adf_to_text(c.get("body")).strip()
            if body:
                who = (c.get("author") or {}).get("displayName") or "unknown"
                when = str(c.get("created") or "")[:10]
                rendered.append(f"{who} ({when}): {body}".replace(" (): ", ": "))
        if rendered:
            blocks.append(Block(kind=BlockKind.HEADING, text="Comments", level=2))
            blocks.extend(Block(kind=BlockKind.PARAGRAPH, text=t) for t in rendered)
        payload = _compact({"jira_key": key, "jira_status": (f.get("status") or {}).get("name")})
        return ParsedDocument(
            title=raw.title or f"{key}: {summary}", blocks=blocks, metadata={"payload": payload}
        )
