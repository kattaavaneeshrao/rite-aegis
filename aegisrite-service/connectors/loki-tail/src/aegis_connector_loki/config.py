"""The loki-tail configuration: the JSON Schema the manifest publishes, and the parsed, checked result.

The schema is what an instance file's ``spec.config`` is validated against before anything runs.
``parse_config`` adds the checks a schema cannot express: the URL is usable and the credentials are consistent
with the secrets given.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

from aegis_connector import ConfigError
from aegis_connector.instance import parse_duration

AuthType = Literal["none", "bearer", "basic"]

MAX_BATCH_LIMIT = 5000
"""Loki's usual server-side cap on lines per query (``max_entries_limit_per_query``)."""

_DURATION_PATTERN = r"^\d+(\.\d+)?(ms|s|m|h)$"

# People often paste a full API address such as http://host:3100/loki/api/v1/query_range.
# The connector adds the API path itself, so a trailing /loki/api/v1[/endpoint] is removed, not doubled.
_API_SUFFIX = re.compile(r"/loki/api/v1(/[a-z_]+)?$")

CONFIG_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["url", "selector"],
    "properties": {
        "url": {
            "type": "string",
            "minLength": 1,
            "description": "Base address of the product's Loki, e.g. http://loki.example:3100.",
        },
        "selector": {
            "type": "string",
            "pattern": r"^\s*\{",
            "maxLength": 4096,
            "description": 'LogQL log query that picks this product\'s logs, e.g. {app="extractor"}.',
        },
        "tenant": {
            "type": "string",
            "minLength": 1,
            "description": "Sent as X-Scope-OrgID when the Loki is multi-tenant.",
        },
        "auth": {
            "type": "string",
            "enum": ["none", "bearer", "basic"],
            "default": "none",
            "description": "bearer needs the 'token' secret; basic needs 'username' and 'password'.",
        },
        "tls": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "verify": {"type": "boolean", "default": True},
                "caBundle": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Path to a CA certificate file.",
                },
            },
        },
        "batchLimit": {
            "type": "integer",
            "minimum": 1,
            "maximum": MAX_BATCH_LIMIT,
            "default": 1000,
            "description": "Lines per request. A window holding more is split into smaller ones.",
        },
        "maxQueriesPerPoll": {
            "type": "integer",
            "minimum": 3,
            "maximum": 500,
            "default": 50,
            "description": "Upper bound on requests per poll; a big backlog takes several polls.",
        },
        "firstRunLookback": {
            "type": "string",
            "pattern": _DURATION_PATTERN,
            "default": "5m",
            "description": "How far back to read on the very first run.",
        },
        "lag": {
            "type": "string",
            "pattern": _DURATION_PATTERN,
            "default": "3s",
            "description": "Never read right up to now: lines reach Loki a moment after they are written.",
        },
        "overlap": {
            "type": "string",
            "pattern": _DURATION_PATTERN,
            "default": "10s",
            "description": "Re-read this much already-read time to catch lines that reached Loki late.",
        },
        "requestTimeout": {"type": "string", "pattern": _DURATION_PATTERN, "default": "15s"},
        "staleAfter": {
            "type": "string",
            "pattern": _DURATION_PATTERN,
            "default": "15m",
            "description": "The connection test warns when the newest line is older than this.",
        },
    },
}

SECRET_SLOTS: list[dict[str, Any]] = [
    {"name": "token", "description": "Bearer token, used when auth is 'bearer'.", "required": False},
    {"name": "username", "description": "Used when auth is 'basic'.", "required": False},
    {"name": "password", "description": "Used when auth is 'basic'.", "required": False},
]


@dataclass(frozen=True, slots=True)
class LokiConfig:
    base_url: str
    selector: str
    tenant: str | None
    auth: AuthType
    tls_verify: bool
    ca_bundle: str | None
    batch_limit: int
    max_queries_per_poll: int
    first_run_lookback_s: float
    lag_s: float
    overlap_s: float
    request_timeout_s: float
    stale_after_s: float

    @property
    def host(self) -> str:
        parts = urlsplit(self.base_url)
        return f"{parts.hostname}:{parts.port}" if parts.port else str(parts.hostname)


def _duration(config: Mapping[str, Any], name: str, default: str) -> float:
    try:
        return parse_duration(config.get(name, default))
    except ValueError as error:
        raise ConfigError(f"{name}: {error}") from error


def _checked_url(raw: str) -> str:
    parts = urlsplit(raw.strip())
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ConfigError(
            f"url {raw!r} must start with http:// or https:// and name a host",
            hint="for example https://loki.example or http://loki.internal:3100",
        )
    if parts.username or parts.password:
        raise ConfigError(
            "the url must not contain a user name or password",
            hint="put credentials in the secrets (token, or username and password), not in the url",
        )
    if parts.query or parts.fragment:
        raise ConfigError(
            "the url must not contain a query string or fragment",
            hint='give only the base address; put the LogQL query in the selector setting, e.g. {job="app"}',
        )
    return _API_SUFFIX.sub("", raw.strip().rstrip("/")).rstrip("/")


def parse_config(config: Mapping[str, Any], secrets: Mapping[str, str]) -> LokiConfig:
    """Turn a schema-valid config and the resolved secrets into a ``LokiConfig``, or raise ``ConfigError``."""
    auth: AuthType = config.get("auth", "none")
    if auth == "bearer" and not secrets.get("token"):
        raise ConfigError(
            "auth is 'bearer' but no 'token' secret was given",
            hint="add secrets.token: env://SOME_VARIABLE to the instance",
        )
    if auth == "basic" and not (secrets.get("username") and secrets.get("password")):
        raise ConfigError(
            "auth is 'basic' but the 'username' and 'password' secrets are not both given",
            hint="add secrets.username and secrets.password to the instance",
        )
    if auth == "none" and (secrets.get("token") or secrets.get("username") or secrets.get("password")):
        raise ConfigError(
            "credentials were given but auth is 'none', so they would never be sent",
            hint="set auth to 'bearer' or 'basic' in spec.config, or remove the secrets",
        )
    tls = config.get("tls", {})
    return LokiConfig(
        base_url=_checked_url(str(config["url"])),
        selector=str(config["selector"]).strip(),
        tenant=config.get("tenant"),
        auth=auth,
        tls_verify=bool(tls.get("verify", True)),
        ca_bundle=tls.get("caBundle"),
        batch_limit=int(config.get("batchLimit", 1000)),
        max_queries_per_poll=int(config.get("maxQueriesPerPoll", 50)),
        first_run_lookback_s=_duration(config, "firstRunLookback", "5m"),
        lag_s=_duration(config, "lag", "3s"),
        overlap_s=_duration(config, "overlap", "10s"),
        request_timeout_s=_duration(config, "requestTimeout", "15s"),
        stale_after_s=_duration(config, "staleAfter", "15m"),
    )
