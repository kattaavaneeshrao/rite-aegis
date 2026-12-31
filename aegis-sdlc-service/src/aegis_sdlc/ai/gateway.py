"""Client for Aegis's LLM gateway: `POST /api/v1/internal/llm/{agent}/complete`.

The wire shape is `LlmCompleteRequest` / `LlmCompleteEnvelope` of `contracts/sdlc-service.v1.yaml`, served by
`backend/app/api/v1/sdlc.py`:

* request body: `{"messages": [{"role": "system"|"user", "content": str, "label": str|null}], "schema": <JSON
  Schema>, "max_tokens": int, "timeout_seconds": float (1 to 300), "incident_id": str|null}`. A message with a
  `label` is data (quoted and screened by the gateway); `label` is only valid on a `user` message and at most
  60 characters. Nothing else is accepted (`extra: forbid`);
* auth: `Authorization: Bearer <compact JWS>`, claims `iss` (our service id), `aud` (`aegis`), `iat`, `exp`, `jti`
  (fresh per attempt: it is single-use) and `bh` (base64url SHA-256 of the exact body bytes);
* answer: `{"success": true, "data": {"content": str|null, "structured": <value>|null, "model_alias", "latency_ms",
  "usage": {"input_tokens", "output_tokens", "attempts"}, "flagged_lines": int, "run_id"}, "error": null}`. With a
  schema, `structured` holds the value;
* errors: `{"success": false, "error": {"code", "message", "details"}}` with 401 (token codes), 404 `unknown_agent` or
  `incident_not_found`, 409 `agent_paused`, 413 `body_too_large` / `input_too_large`, 422 `invalid_request` /
  `invalid_schema`, 429 `rate_limited` (+ `Retry-After`), 502 `model_error` / `invalid_output`, 503 `no_model` /
  `model_down` / `jwks_unavailable` / `store_unavailable`, 504 `model_timeout` / `no_time`.
"""

from __future__ import annotations

import asyncio
import json
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError

from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import Stage
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.integrations.aegis.errors import (
    LLMAuthError,
    LLMError,
    LLMRateLimited,
    LLMRejected,
    LLMServerError,
    LLMTimeout,
    LLMUnavailable,
    LLMUnreachable,
)
from aegis_sdlc.security.jws import make_token
from aegis_sdlc.security.keys import Signer

AEGIS_AUDIENCE = "aegis"
_LABEL_CHARS = 60
AGENT_KEYS: Mapping[Stage, str] = {
    Stage.PRE_QA: "sdlc_pre_qa",
    Stage.PLANNER: "sdlc_planner",
    Stage.QA: "sdlc_qa",
    Stage.CODER: "sdlc_coder",
    Stage.REVIEWER: "sdlc_reviewer",
    Stage.POST_QA: "sdlc_post_qa",
}
# the Supervisor decides which agent runs next and when, and the Dev Lead runs the Coder and Dev QA; neither is a
# stage, so they have no entry above
SUPERVISOR_AGENT_KEY = "sdlc_supervisor"
DEV_LEAD_AGENT_KEY = "sdlc_dev_lead"
_AGENTS = frozenset({*AGENT_KEYS.values(), SUPERVISOR_AGENT_KEY, DEV_LEAD_AGENT_KEY})


def agent_key_for(stage: Stage) -> str:
    """The Aegis agent key of a stage that calls a model.

    Raises:
        ValueError: The stage has no agent (tester, scanner, publisher).
    """
    try:
        return AGENT_KEYS[stage]
    except KeyError:
        raise ValueError(f"stage {stage.value} has no model agent") from None


@dataclass(frozen=True)
class LLMMessage:
    """One message. `data_label` marks text read from a product or repository: the gateway quotes it as data."""

    role: Literal["system", "user"]
    content: str
    data_label: str | None = None


@dataclass(frozen=True)
class LLMCompletion:
    """What the gateway returned for one call."""

    value: JsonValue
    model: str = ""
    attempts: int = 1
    latency_ms: int = 0
    input_tokens: int | None = None
    output_tokens: int | None = None
    flagged_lines: int = 0
    run_id: str = ""


class LLMClient(Protocol):
    """What the loop needs; tests pass a scripted implementation."""

    async def complete(
        self,
        agent: str,
        messages: Sequence[LLMMessage],
        schema: Mapping[str, JsonValue],
        *,
        incident_id: str | None,
        timeout_s: float,
    ) -> LLMCompletion:
        """Return a completion whose `value` matches `schema`.

        Raises:
            LLMError: Any failure (see `agents.errors`).
        """
        ...


class _Usage(BaseModel):
    input_tokens: int | None = None
    output_tokens: int | None = None
    attempts: int = 1


class _Data(BaseModel):
    model_config = ConfigDict(extra="ignore", protected_namespaces=())

    content: str | None = None
    structured: JsonValue = None
    model_alias: str = ""
    latency_ms: int = 0
    usage: _Usage = _Usage()
    flagged_lines: int = 0
    run_id: str = ""


class _Error(BaseModel):
    model_config = ConfigDict(extra="ignore")

    code: str = ""
    details: dict[str, JsonValue] = {}


class _Envelope(BaseModel):
    model_config = ConfigDict(extra="ignore")

    success: bool = False
    data: _Data | None = None
    error: _Error | None = None


# error codes after which the same call may succeed with a fresh token: Aegis could not decide, not "no"
_TRANSIENT = frozenset({"jwks_unavailable", "store_unavailable"})
# the gateway had no completion for this call (the loop ends the run as `llm_unavailable`)
_UNAVAILABLE = frozenset(
    {
        "no_model",
        "model_down",
        "agent_paused",
        "invalid_output",
        "model_error",
        "model_timeout",
        "no_time",
        "input_too_large",
    }
)


class AegisLLMClient:
    """Signed HTTP client for the gateway.

    Args:
        base_url: Aegis base URL (`SDLC_AEGIS_BASE_URL`).
        signer: Our signing key (the one behind `/.well-known/jwks.json`).
        service_id: Our `iss`.
        audience: Aegis's id, the `aud` of our tokens (`SDLC_AEGIS_AUDIENCE`).
        max_retries: Extra attempts after a transient refusal (503 `jwks_unavailable` / `store_unavailable`) or an
            answer with no readable body from a 5xx.
        max_tokens: The most tokens the model may write per call (`max_tokens` of the request).
        http: Optional shared client (tests inject a mock transport).
        backoff_s: Base of the exponential wait between retries.
    """

    def __init__(
        self,
        *,
        base_url: str,
        signer: Signer,
        service_id: str,
        audience: str = AEGIS_AUDIENCE,
        max_retries: int = 2,
        http: httpx.AsyncClient | None = None,
        backoff_s: float = 0.5,
        max_tokens: int = 8192,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._signer = signer
        self._service_id = service_id
        self._audience = audience
        self._retries = max(0, max_retries)
        self._http = http
        self._backoff = backoff_s
        self._max_tokens = max_tokens

    async def complete(
        self,
        agent: str,
        messages: Sequence[LLMMessage],
        schema: Mapping[str, JsonValue],
        *,
        incident_id: str | None = None,
        timeout_s: float,
    ) -> LLMCompletion:
        """Ask the gateway for one structured completion.

        Raises:
            ValueError: `agent` is not one of the four SDLC agents.
            LLMAuthError: Aegis refused the token.
            LLMRateLimited: HTTP 429.
            LLMTimeout: The call timed out.
            LLMUnreachable: Network failure.
            LLMServerError: A transient 5xx after `max_retries` retries.
            LLMRejected: Another 4xx (unknown agent or incident, bad request or schema, too large).
            LLMUnavailable: The gateway had no completion (`no_model`, `model_down`, `agent_paused`,
                `invalid_output`, `model_error`, `model_timeout`, `no_time`, `input_too_large`).
        """
        if agent not in _AGENTS:
            raise ValueError(f"unknown agent {agent!r}")
        payload: dict[str, JsonValue] = {
            "messages": [_part(m) for m in messages],
            "schema": dict(schema),
            "max_tokens": self._max_tokens,
            "timeout_seconds": min(max(timeout_s, 1.0), 300.0),
        }
        if incident_id:
            payload["incident_id"] = incident_id
        # no sort_keys: the order of the schema's properties is the order a model behind structured output writes them
        # in, and the loop's schema puts `thought` before `tool` and `args` so the model reasons before it acts
        body = json.dumps(payload, separators=(",", ":")).encode()
        url = f"{self._base_url}/api/v1/internal/llm/{agent}/complete"
        last: LLMServerError | None = None
        for attempt in range(self._retries + 1):
            if attempt:
                await asyncio.sleep(self._backoff * 2 ** (attempt - 1) * (0.5 + random.random()))  # noqa: S311
            # a token is single-use: every attempt signs its own
            token, _ = make_token(self._signer, iss=self._service_id, aud=self._audience, body=body)
            response = await self._post(url, body, token, timeout_s)
            envelope = _envelope(response)
            if response.status_code >= 500 and (
                envelope is None or envelope.error is None or envelope.error.code in _TRANSIENT
            ):
                last = LLMServerError(response.status_code)
                continue
            return self._read(response, envelope)
        assert last is not None
        raise last

    async def _post(self, url: str, body: bytes, token: str, timeout_s: float) -> httpx.Response:
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        # the gateway gets the model's time plus a little for transport
        timeout = httpx.Timeout(timeout_s + 5.0)
        try:
            if self._http is not None:
                return await self._http.post(url, content=body, headers=headers, timeout=timeout)
            async with httpx.AsyncClient(follow_redirects=False) as http:
                return await http.post(url, content=body, headers=headers, timeout=timeout)
        except httpx.TimeoutException as exc:
            raise LLMTimeout() from exc
        except httpx.HTTPError as exc:
            raise LLMUnreachable(type(exc).__name__) from exc

    @staticmethod
    def _read(response: httpx.Response, envelope: _Envelope | None) -> LLMCompletion:
        status = response.status_code
        code = envelope.error.code if envelope and envelope.error else ""
        if status in (401, 403):
            raise LLMAuthError(f"Aegis refused the service token ({code})" if code else "")
        if status == httpx.codes.TOO_MANY_REQUESTS:
            raw = response.headers.get("retry-after", "")
            raise LLMRateLimited(float(raw) if raw.isdigit() else None)
        if code in _UNAVAILABLE:
            detail = ""
            if envelope and envelope.error:
                detail = str(envelope.error.details.get("reason", ""))
            raise LLMUnavailable(code, detail)
        if status >= 500:
            raise LLMServerError(status)
        if status != httpx.codes.OK:
            raise LLMRejected(status, code)
        if envelope is None or not envelope.success or envelope.data is None:
            raise LLMError("bad_reply", "Aegis answered with an unexpected body")
        data = envelope.data
        if data.structured is None:
            raise LLMError("bad_reply", "Aegis answered without a structured value")
        return LLMCompletion(
            value=data.structured,
            model=data.model_alias,
            attempts=data.usage.attempts,
            latency_ms=data.latency_ms,
            input_tokens=data.usage.input_tokens,
            output_tokens=data.usage.output_tokens,
            flagged_lines=data.flagged_lines,
            run_id=data.run_id,
        )


def _part(message: LLMMessage) -> dict[str, JsonValue]:
    """One message as `LlmPart`: `label` (at most 60 characters) only on a user message."""
    part: dict[str, JsonValue] = {"role": message.role, "content": message.content}
    if message.data_label and message.role == "user":
        part["label"] = message.data_label[:_LABEL_CHARS]
    return part


def _envelope(response: httpx.Response) -> _Envelope | None:
    try:
        return _Envelope.model_validate_json(response.content)
    except ValidationError:
        return None


def llm_client_from_settings(settings: Settings, signer: Signer) -> AegisLLMClient:
    """The production client: Aegis URL and retries from the settings."""
    return AegisLLMClient(
        base_url=settings.aegis_base_url,
        signer=signer,
        service_id=settings.service_id,
        audience=settings.aegis_audience,
        max_retries=settings.llm_max_retries,
        max_tokens=settings.llm_max_output_tokens,
    )
