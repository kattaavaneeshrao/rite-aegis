"""A small, read-only client for Loki's HTTP API, and the translation of everything that can go wrong into the
SDK's error classes (retry later, or a person must fix something).

Only GET is ever used. Redirects are not followed, so credentials can never be forwarded to another host.
"""

from __future__ import annotations

import ssl
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Literal

import httpx
from aegis_connector import AuthError, ConfigError, RateLimitedError, SourceUnavailableError

from aegis_connector_loki.config import LokiConfig

USER_AGENT = "aegis-connector-loki/0.1"
_BODY_EXCERPT = 300


@dataclass(frozen=True, slots=True)
class LogEntry:
    """One line as Loki returned it."""

    ts_ns: int
    line: str
    labels: Mapping[str, str]


def _excerpt(response: httpx.Response) -> str:
    text = response.text.strip().replace("\n", " ")
    return text[:_BODY_EXCERPT] + ("..." if len(text) > _BODY_EXCERPT else "")


def _retry_after(response: httpx.Response) -> float | None:
    raw = response.headers.get("Retry-After")
    try:
        return float(raw) if raw is not None else None
    except ValueError:
        return None


def _is_certificate_problem(error: BaseException | None) -> bool:
    while error is not None:
        if isinstance(error, ssl.SSLCertVerificationError):
            return True
        error = error.__cause__ or error.__context__
    return False


@contextmanager
def _translate_transport_errors(config: LokiConfig) -> Any:
    """Turn connection-level failures into SDK errors."""
    try:
        yield
    except httpx.TimeoutException as error:
        raise SourceUnavailableError(
            f"Loki at {config.host} did not answer within {config.request_timeout_s:g} s",
            hint="check the address and that Loki is not overloaded; raise requestTimeout if it is just slow",
        ) from error
    except httpx.TransportError as error:
        if _is_certificate_problem(error):
            raise ConfigError(
                f"the TLS certificate of {config.host} could not be verified",
                hint=(
                    "give the CA certificate as tls.caBundle (a file path), "
                    "or as a last resort set tls.verify: false"
                ),
            ) from error
        raise SourceUnavailableError(
            f"could not connect to Loki at {config.host}: {type(error).__name__}",
            hint="check the url, that Aegis's network can reach it, and that Loki is running",
        ) from error


def _raise_for_status(response: httpx.Response, config: LokiConfig) -> None:
    status = response.status_code
    if status < 400:
        return
    if status in (401, 403):
        raise AuthError(
            f"Loki rejected the request (HTTP {status})",
            hint="check the token or password, and if this Loki is multi-tenant, the 'tenant' setting",
        )
    if status == 404:
        raise ConfigError(
            f"Loki's API was not found at {config.base_url} (HTTP 404)",
            hint="check the url: the API must be at <url>/loki/api/v1/..., including any gateway path prefix",
        )
    if status == 429:
        raise RateLimitedError(
            "Loki is rate limiting this connector (HTTP 429)", retry_after=_retry_after(response)
        )
    if status in (400, 413, 422):
        raise ConfigError(
            f"Loki refused the query (HTTP {status}): {_excerpt(response)}",
            hint="check the selector and the batchLimit; Loki's message above says what it did not like",
        )
    raise SourceUnavailableError(
        f"Loki answered HTTP {status}: {_excerpt(response)}",
        hint="Loki may be restarting or overloaded; the connector will retry",
    )


def _json(response: httpx.Response) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError as error:
        raise SourceUnavailableError(
            "Loki's answer was not JSON",
            hint="the url may point at something that is not Loki, such as a login page or a proxy error",
        ) from error
    if not isinstance(payload, dict) or payload.get("status") != "success":
        raise SourceUnavailableError(f"Loki's answer was unexpected: {_excerpt(response)}")
    return payload


class LokiClient:
    def __init__(
        self,
        config: LokiConfig,
        secrets: Mapping[str, str],
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._config = config
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if config.tenant:
            headers["X-Scope-OrgID"] = config.tenant
        auth: httpx.Auth | None = None
        if config.auth == "bearer":
            headers["Authorization"] = f"Bearer {secrets['token']}"
        elif config.auth == "basic":
            auth = httpx.BasicAuth(secrets["username"], secrets["password"])
        verify: ssl.SSLContext | bool = config.tls_verify
        if config.tls_verify and config.ca_bundle:
            verify = ssl.create_default_context(cafile=config.ca_bundle)
        self._http = httpx.AsyncClient(
            base_url=config.base_url,
            headers=headers,
            auth=auth,
            timeout=config.request_timeout_s,
            verify=verify,
            follow_redirects=False,
            transport=transport,
            limits=httpx.Limits(max_connections=2, max_keepalive_connections=1),
        )

    async def _get(self, path: str, params: Mapping[str, str | int] | None = None) -> httpx.Response:
        with _translate_transport_errors(self._config):
            return await self._http.get(path, params=dict(params) if params else None)

    async def label_names(self, start_ns: int, end_ns: int) -> list[str]:
        response = await self._get("/loki/api/v1/labels", {"start": start_ns, "end": end_ns})
        _raise_for_status(response, self._config)
        data = _json(response).get("data")
        if not isinstance(data, list):
            raise SourceUnavailableError("Loki's label list was unexpected")
        return sorted(str(name) for name in data)

    async def query_range(
        self,
        *,
        start_ns: int,
        end_ns: int,
        limit: int,
        direction: Literal["forward", "backward"],
    ) -> list[LogEntry]:
        """Log lines in ``[start_ns, end_ns)`` for the configured selector."""
        response = await self._get(
            "/loki/api/v1/query_range",
            {
                "query": self._config.selector,
                "start": start_ns,
                "end": end_ns,
                "limit": limit,
                "direction": direction,
            },
        )
        _raise_for_status(response, self._config)
        data = _json(response).get("data")
        if not isinstance(data, dict):
            raise SourceUnavailableError("Loki's answer had no data")
        if data.get("resultType") != "streams":
            raise ConfigError(
                f"the selector returned '{data.get('resultType')}', not log lines",
                hint=(
                    'the selector must be a log query like {app="x"} (line filters allowed), '
                    "not a metric query"
                ),
            )
        return _entries(data.get("result"))

    async def aclose(self) -> None:
        await self._http.aclose()


def _entries(result: object) -> list[LogEntry]:
    if not isinstance(result, list):
        raise SourceUnavailableError("Loki's answer had no result list")
    entries: list[LogEntry] = []
    for stream in result:
        try:
            labels = {str(k): str(v) for k, v in stream.get("stream", {}).items()}
            for value in stream["values"]:
                entries.append(LogEntry(ts_ns=int(value[0]), line=str(value[1]), labels=labels))
        except (AttributeError, KeyError, IndexError, TypeError, ValueError) as error:
            raise SourceUnavailableError(
                f"Loki's answer had a line in an unexpected shape ({type(error).__name__})"
            ) from error
    return entries
