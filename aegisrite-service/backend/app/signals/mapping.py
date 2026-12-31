"""A product's signal mapping: where level, component, entity, request id and HTTP status come
from (G4).

Each application's mapping is set by an Admin in the Catalog, or by a pack import, and kept in the
database (app.services.log_settings, story A-04); a pack's source is its `signals.yaml`. For each
field the first source that gives a value wins: a stream label, then a field of the line when it
is JSON, then the `value` group of a regex over the line. Extra attributes (event, error code,
...) are copied into `data.attributes` so rules can match on them whether the product labels them
or logs them.

An HTTP status sets the level when the line's own level says less: a status in
`error_statuses` (by default every 5xx; an Admin can add "4xx" or single codes such as "401")
makes the line an error, and any other 4xx a warning, so its patterns are counted in Log
Patterns but never open an incident. The status is kept as the `http_status` attribute.
"""

import json
import re
from functools import cached_property
from pathlib import Path
from typing import Any

import yaml
from aegis_connector.events import SignalEvent
from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator

from app.services.packs import PACKS_DIR

LEVELS = ("debug", "info", "warn", "error", "fatal")
MAX_VALUE_CHARS = 256
STATUS_ENTRY = re.compile(r"^[1-5](?:xx|\d\d)$")
SERIOUS = ("error", "fatal")


class FieldSource(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    labels: tuple[str, ...] = ()
    json_keys: tuple[str, ...] = Field(default=(), alias="json")
    regex: str | None = None

    @field_validator("regex")
    @classmethod
    def _regex_has_value_group(cls, value: str | None) -> str | None:
        if value is not None and "value" not in re.compile(value).groupindex:
            raise ValueError("the regex needs a named group 'value'")
        return value

    @cached_property
    def pattern(self) -> re.Pattern[str] | None:
        return re.compile(self.regex) if self.regex else None


class Fields(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    level: FieldSource = FieldSource()
    component: FieldSource = FieldSource()
    entity: FieldSource = FieldSource()
    request_id: FieldSource = FieldSource()
    status: FieldSource = FieldSource()  # an HTTP response status


class SignalMapping(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    product: str = Field(pattern=r"^[A-Z][A-Z0-9_]{0,31}$")
    fields: Fields = Fields()
    attributes: dict[str, FieldSource] = Field(default_factory=dict)
    # Spellings folded into LEVELS, lower case.
    levels: dict[str, str] = Field(default_factory=dict)
    # HTTP statuses that make a line an error: a class ("5xx", "4xx") or a code ("401").
    error_statuses: tuple[str, ...] = ("5xx",)

    @field_validator("error_statuses")
    @classmethod
    def _statuses_are_known(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        cleaned = tuple(dict.fromkeys(v.strip().lower() for v in value if v.strip()))
        wrong = [v for v in cleaned if not STATUS_ENTRY.match(v)]
        if wrong:
            raise ValueError(
                f"error statuses are classes such as 5xx or codes such as 401: {', '.join(wrong)}"
            )
        return cleaned

    @field_validator("levels")
    @classmethod
    def _levels_are_known(cls, value: dict[str, str]) -> dict[str, str]:
        unknown = sorted(target for target in value.values() if target not in LEVELS)
        if unknown:
            raise ValueError(f"levels map to unknown levels: {', '.join(unknown)}")
        return {k.lower(): v for k, v in value.items()}

    def apply(self, event: SignalEvent) -> SignalEvent:
        """Fill the envelope's level, component, entity and request id, and data.attributes.
        Values the connector already set are kept."""
        line = _Line(event)
        level = event.level or self._level(line.first(self.fields.level))
        attributes: dict[str, JsonValue] = {
            name: value
            for name, source in self.attributes.items()
            if (value := line.first(source)) is not None
        }
        status = _status(line.first(self.fields.status))
        if status is not None:
            attributes["http_status"] = status
            level = self.status_level(status, level)
        data = dict(event.data)
        if attributes:
            data["attributes"] = attributes
        return event.model_copy(
            update={
                "level": level,
                "component_instance_id": event.component_instance_id
                or line.first(self.fields.component),
                "entity_id": event.entity_id or line.first(self.fields.entity),
                "request_id": event.request_id or line.first(self.fields.request_id),
                "data": data,
            }
        )

    def status_level(self, status: int, level: str | None) -> str | None:
        """The level a line with this HTTP status gets: never lower than its own."""
        if level in SERIOUS:
            return level
        if f"{status // 100}xx" in self.error_statuses or str(status) in self.error_statuses:
            return "error"
        if 400 <= status < 500 and level != "warn":
            return "warn"
        return level

    def _level(self, value: str | None) -> str | None:
        if value is None:
            return None
        level = value.strip().lower()
        level = self.levels.get(level, level)
        return level if level in LEVELS else None


class _Line:
    """One event's labels, text and (if the text is a JSON object) its fields."""

    def __init__(self, event: SignalEvent) -> None:
        labels = event.data.get("labels")
        self.labels: dict[str, Any] = labels if isinstance(labels, dict) else {}
        message = event.data.get("message")
        self.text = message if isinstance(message, str) else ""
        self._json: dict[str, Any] | None = None
        self._parsed = False

    @property
    def json(self) -> dict[str, Any]:
        if not self._parsed:
            self._parsed = True
            if self.text.lstrip().startswith("{"):
                try:
                    value = json.loads(self.text)
                except ValueError:
                    value = None
                self._json = value if isinstance(value, dict) else None
        return self._json or {}

    def first(self, source: FieldSource) -> str | None:
        for key in source.labels:
            if (value := _text(self.labels.get(key))) is not None:
                return value
        for key in source.json_keys:
            if (value := _text(self.json.get(key))) is not None:
                return value
        if source.pattern is not None and (match := source.pattern.search(self.text)):
            return _text(match.group("value"))
        return None


def _status(value: str | None) -> int | None:
    """An HTTP status read from a line: a whole number from 100 to 599."""
    if value is None or not value.isdigit():
        return None
    status = int(value)
    return status if 100 <= status <= 599 else None


def _text(value: object) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str | int | float):
        text = str(value).strip()
        return text[:MAX_VALUE_CHARS] if text else None
    return None


def mapping_path(product: str, packs_dir: Path = PACKS_DIR) -> Path:
    return packs_dir / product.lower() / "signals.yaml"


def load_mapping(product: str, packs_dir: Path = PACKS_DIR) -> SignalMapping:
    """Read and check a pack's mapping from its source file, for tests and tools; a missing or
    invalid file raises ValueError. Aegis itself reads the database."""
    path = mapping_path(product, packs_dir)
    if not path.is_file():
        raise ValueError(f"{product} has no signal mapping at {path}")
    mapping = SignalMapping.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    if mapping.product != product:
        raise ValueError(f"{path} is for {mapping.product}, not {product}")
    return mapping
