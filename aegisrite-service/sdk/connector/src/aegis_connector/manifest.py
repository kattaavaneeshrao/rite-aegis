"""The connector manifest (TRD 9.6, "Connector manifest").

``describe()`` returns one of these. It says what the connector is, what it can do, what its settings look
like (a JSON Schema, which also drives the admin form), which secrets it needs, and which hosts it may
reach. The egress list is what a Kubernetes network policy is generated from, so it must be honest.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any
from urllib.parse import urlsplit

import jsonschema
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from aegis_connector.errors import ConfigError

_SEMVER = re.compile(r"^\d+\.\d+\.\d+(-[0-9A-Za-z.-]+)?(\+[0-9A-Za-z.-]+)?$")
_TEMPLATE = re.compile(r"\{\{\s*config\.([A-Za-z0-9_.]+)\s*\}\}")
_DEFAULT_PORTS = {"http": 80, "https": 443}


class Capability(StrEnum):
    CHECKS = "checks"
    STATE = "state"
    LOGS = "logs"
    METRICS = "metrics"
    DOCUMENTS = "documents"


class SecretSlot(BaseModel):
    """A named place the connector needs a secret, e.g. ``token``. The value is never in the manifest."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    description: str = ""
    required: bool = True


class CheckSpec(BaseModel):
    """A named health check the connector can run through ``run_check``."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    description: str = ""
    parameters: dict[str, Any] = Field(default_factory=dict, description="JSON Schema for the parameters")


class EgressRule(BaseModel):
    """A host the connector may reach. Give either ``url`` or ``host`` (and optionally ``port``).

    Values may use ``{{config.some.path}}`` to take the address from the instance configuration.
    """

    model_config = ConfigDict(extra="forbid")

    url: str | None = None
    host: str | None = None
    port: int | None = Field(default=None, ge=1, le=65535)

    @model_validator(mode="after")
    def _one_form(self) -> EgressRule:
        if (self.url is None) == (self.host is None):
            raise ValueError("give exactly one of 'url' or 'host'")
        if self.url is not None and self.port is not None:
            raise ValueError("'port' goes with 'host'; a url already carries its port")
        return self


class Resources(BaseModel):
    """What the connector's pod is allowed to use."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    cpu: str = "250m"
    memory: str = "256Mi"
    max_events_per_second: int = Field(default=500, ge=1, alias="maxEventsPerSecond")


class Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    id: str = Field(pattern=r"^[a-z][a-z0-9-]*$", description="The connector type, e.g. loki-tail")
    version: str
    publisher: str = Field(min_length=1)
    description: str = ""
    capabilities: list[Capability] = Field(min_length=1)
    config_schema: dict[str, Any] = Field(alias="configSchema")
    secrets: list[SecretSlot] = Field(default_factory=list)
    checks: list[CheckSpec] = Field(default_factory=list)
    egress: list[EgressRule] = Field(default_factory=list)
    resources: Resources = Field(default_factory=Resources)
    min_aegis_version: str = Field(default="1.0", alias="minAegisVersion")

    @field_validator("version")
    @classmethod
    def _semver(cls, value: str) -> str:
        if not _SEMVER.match(value):
            raise ValueError(f"{value!r} is not a semantic version like 1.2.3")
        return value

    @field_validator("config_schema")
    @classmethod
    def _schema_is_valid(cls, value: dict[str, Any]) -> dict[str, Any]:
        try:
            jsonschema.Draft202012Validator.check_schema(value)
        except jsonschema.SchemaError as error:
            raise ValueError(f"configSchema is not a valid JSON Schema: {error.message}") from error
        return value

    @model_validator(mode="after")
    def _consistent(self) -> Manifest:
        names = [slot.name for slot in self.secrets]
        if len(names) != len(set(names)):
            raise ValueError("secret slot names must be unique")
        check_ids = [check.id for check in self.checks]
        if len(check_ids) != len(set(check_ids)):
            raise ValueError("check ids must be unique")
        if self.checks and Capability.CHECKS not in self.capabilities:
            raise ValueError("the manifest declares checks but not the 'checks' capability")
        return self


@dataclass(frozen=True, order=True, slots=True)
class Endpoint:
    """One host and port a connector will connect to."""

    host: str
    port: int | None

    def __str__(self) -> str:
        return self.host if self.port is None else f"{self.host}:{self.port}"


def _lookup(config: Mapping[str, Any], path: str) -> str:
    node: Any = config
    for part in path.split("."):
        if not isinstance(node, Mapping) or part not in node:
            raise ConfigError(
                f"the manifest's egress list refers to config.{path}, which the configuration lacks",
                hint=f"set '{path}' in the instance's config",
            )
        node = node[part]
    return str(node)


def _fill(template: str, config: Mapping[str, Any]) -> str:
    return _TEMPLATE.sub(lambda match: _lookup(config, match.group(1)), template)


def resolve_egress(manifest: Manifest, config: Mapping[str, Any]) -> list[Endpoint]:
    """The concrete hosts and ports this instance will reach, sorted and without duplicates."""
    found: set[Endpoint] = set()
    for rule in manifest.egress:
        if rule.url is not None:
            filled = _fill(rule.url, config)
            parts = urlsplit(filled)
            if not parts.hostname:
                raise ConfigError(f"egress url {filled!r} has no host", hint="check the url in the config")
            port = parts.port or _DEFAULT_PORTS.get(parts.scheme)
            found.add(Endpoint(parts.hostname, port))
        else:
            # guaranteed by the model validator
            if rule.host is None:
                raise RuntimeError("an egress rule has neither a host nor a URL")
            found.add(Endpoint(_fill(rule.host, config), rule.port))
    return sorted(found)
