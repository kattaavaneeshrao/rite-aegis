"""The instance file: one connector configured for one product and environment.

```yaml
apiVersion: aegis/v1
kind: ConnectorInstance
metadata:
  id: ritesync-stallion-loki
  product: ritesync
  environment: STALLION_PROD
spec:
  type: loki-tail
  schedule: {interval: 5s}
  config: {url: https://loki.example, selector: '{app="extractor"}'}
  secrets: {token: env://RITESYNC_LOKI_TOKEN}
```

``config`` is checked against the connector's manifest, so a mistake is reported with the exact field
before anything runs.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any, Literal

import jsonschema
import yaml
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, ValidationError, field_validator

from aegis_connector.errors import ConfigError
from aegis_connector.events import InstanceIdentity
from aegis_connector.manifest import Manifest

_DURATION = re.compile(r"^(?P<amount>\d+(?:\.\d+)?)(?P<unit>ms|s|m|h)$")
_UNIT_SECONDS = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}
_SECRET_REFERENCE = re.compile(r"^[a-z][a-z0-9+.-]*://.+$")


def parse_duration(value: object) -> float:
    """``'500ms'``, ``'5s'``, ``'2m'``, ``'1h'`` or a plain number of seconds, as seconds."""
    if isinstance(value, bool):
        raise ValueError("a duration is not a boolean")
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, str):
        match = _DURATION.match(value.strip())
        if match:
            return float(match.group("amount")) * _UNIT_SECONDS[match.group("unit")]
    raise ValueError(f"{value!r} is not a duration such as 500ms, 5s, 2m or 1h")


Seconds = Annotated[float, BeforeValidator(parse_duration), Field(gt=0)]


class InstanceMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    product: str = Field(min_length=1)
    environment: str = Field(min_length=1)
    component_instance_id: str | None = Field(default=None, alias="componentInstanceId")


class Schedule(BaseModel):
    """How often the runner polls, and how far it backs off when the source is struggling."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    interval: Seconds = 5.0
    max_backoff: Seconds = Field(default=60.0, alias="maxBackoff")


class InstanceSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: str = Field(pattern=r"^[a-z][a-z0-9-]*$")
    schedule: Schedule = Field(default_factory=Schedule)
    config: dict[str, Any] = Field(default_factory=dict)
    secrets: dict[str, str] = Field(default_factory=dict)

    @field_validator("secrets")
    @classmethod
    def _references_only(cls, value: dict[str, str]) -> dict[str, str]:
        for slot, reference in value.items():
            if not _SECRET_REFERENCE.match(reference):
                raise ValueError(
                    f"secrets.{slot} must be a reference such as env://NAME, never the secret itself"
                )
        return value


class ConnectorInstance(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    api_version: Literal["aegis/v1"] = Field(alias="apiVersion")
    kind: Literal["ConnectorInstance"]
    metadata: InstanceMetadata
    spec: InstanceSpec

    @property
    def identity(self) -> InstanceIdentity:
        meta = self.metadata
        return InstanceIdentity(
            id=meta.id,
            product=meta.product,
            environment=meta.environment,
            component_instance_id=meta.component_instance_id,
        )


def _describe_validation_error(error: ValidationError) -> str:
    lines = []
    for problem in error.errors():
        location = ".".join(str(part) for part in problem["loc"]) or "(file)"
        lines.append(f"  {location}: {problem['msg']}")
    return "\n".join(lines)


def parse_instance(document: object, *, source: str = "instance") -> ConnectorInstance:
    """Validate an already-parsed document. Raises ``ConfigError`` listing every problem."""
    try:
        return ConnectorInstance.model_validate(document)
    except ValidationError as error:
        raise ConfigError(
            f"{source} is not a valid connector instance:\n{_describe_validation_error(error)}"
        ) from error


def load_instance(path: Path) -> ConnectorInstance:
    """Read and validate an instance file (YAML or JSON)."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise ConfigError(f"cannot read {path}: {error.strerror or type(error).__name__}") from error
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError as error:
        raise ConfigError(f"{path} is not valid YAML: {error}") from error
    return parse_instance(document, source=str(path))


def _fill_defaults(schema: Mapping[str, Any], value: dict[str, Any]) -> None:
    properties = schema.get("properties")
    if not isinstance(properties, Mapping):
        return
    for name, sub_schema in properties.items():
        if not isinstance(sub_schema, Mapping):
            continue
        if name not in value and "default" in sub_schema:
            value[name] = copy.deepcopy(sub_schema["default"])
        nested = value.get(name)
        if sub_schema.get("type") == "object" and isinstance(nested, dict):
            _fill_defaults(sub_schema, nested)


def with_defaults(manifest: Manifest, config: Mapping[str, Any]) -> dict[str, Any]:
    """A copy of ``config`` with the schema's ``default`` values filled in, so connectors need not."""
    filled = copy.deepcopy(dict(config))
    _fill_defaults(manifest.config_schema, filled)
    return filled


def validate_config(manifest: Manifest, config: Mapping[str, Any]) -> None:
    """Check ``config`` against the manifest's schema. Raises ``ConfigError`` listing every problem."""
    validator = jsonschema.Draft202012Validator(manifest.config_schema)
    problems = sorted(validator.iter_errors(dict(config)), key=lambda e: [str(p) for p in e.absolute_path])
    if not problems:
        return
    lines = []
    for problem in problems:
        location = ".".join(str(part) for part in problem.absolute_path) or "(config)"
        lines.append(f"  {location}: {problem.message}")
    raise ConfigError(
        f"the configuration for '{manifest.id}' is not valid:\n" + "\n".join(lines),
        hint="fix the fields above in spec.config",
    )
