"""AegisLLMClient: wire shape, signed token, answer mapping and error codes."""

from __future__ import annotations

import json

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from aegis_sdlc.ai.gateway import AegisLLMClient, LLMCompletion, LLMMessage, agent_key_for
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
from aegis_sdlc.security.jws import verify_token
from aegis_sdlc.security.keys import LocalKeySigner, public_jwks

SIGNER = LocalKeySigner(Ed25519PrivateKey.generate(), "k1")
OK: dict[str, JsonValue] = {
    "success": True,
    "data": {
        "structured": {"tool": "x"},
        "model_alias": "alias",
        "latency_ms": 5,
        "usage": {"input_tokens": 3, "output_tokens": 4, "attempts": 2},
        "flagged_lines": 7,
        "run_id": "r1",
    },
    "error": None,
}


def _err(code: str) -> dict[str, JsonValue]:
    return {
        "success": False,
        "data": None,
        "error": {"code": code, "message": "m", "details": {"reason": "why"}},
    }


def _client(transport: httpx.MockTransport, **kw: int) -> AegisLLMClient:
    return AegisLLMClient(
        base_url="http://aegis/",
        signer=SIGNER,
        service_id="sdlc",
        audience="aud-x",
        backoff_s=0.0,
        http=httpx.AsyncClient(transport=transport),
        **kw,
    )


async def _call(c: AegisLLMClient, timeout_s: float = 30, incident: str | None = "INC-1") -> LLMCompletion:
    return await c.complete(
        "sdlc_coder",
        [LLMMessage("system", "s"), LLMMessage("user", "u", "x" * 80)],
        {"type": "object"},
        incident_id=incident,
        timeout_s=timeout_s,
    )


async def test_request_wire_shape_and_signed_token() -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json=OK)

    out = await _call(_client(httpx.MockTransport(handler), max_tokens=999))
    req = seen[0]
    assert req.url.path == "/api/v1/internal/llm/sdlc_coder/complete"
    body = json.loads(req.content)
    assert set(body) == {"messages", "schema", "max_tokens", "timeout_seconds", "incident_id"}
    assert body["max_tokens"] == 999 and body["incident_id"] == "INC-1" and body["timeout_seconds"] == 30
    assert body["messages"][0] == {"role": "system", "content": "s"}
    assert body["messages"][1]["label"] == "x" * 60
    token = req.headers["authorization"].removeprefix("Bearer ")
    claims = verify_token(
        token,
        public_jwks(SIGNER),
        expected_iss="sdlc",
        expected_aud="aud-x",
        body=req.content,
        max_lifetime=300,
        skew=30,
    )
    assert claims["iss"] == "sdlc"
    assert out.value == {"tool": "x"} and out.model == "alias" and out.flagged_lines == 7
    assert out.input_tokens == 3 and out.output_tokens == 4 and out.attempts == 2


async def test_schema_property_order_reaches_the_wire() -> None:
    # a model behind structured output writes properties in schema order: `thought` has to come before `args`
    seen: list[bytes] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.content)
        return httpx.Response(200, json=OK)

    schema: dict[str, JsonValue] = {
        "type": "object",
        "properties": {"thought": {"type": "string"}, "tool": {"type": "string"}, "args": {"type": "object"}},
        "required": ["thought", "tool", "args"],
    }
    c = _client(httpx.MockTransport(handler))
    await c.complete("sdlc_coder", [LLMMessage("user", "u")], schema, incident_id=None, timeout_s=30)
    sent = json.loads(seen[0])["schema"]
    assert list(sent["properties"]) == ["thought", "tool", "args"]
    assert sent["required"] == ["thought", "tool", "args"]


@pytest.mark.parametrize(("asked", "sent"), [(0.2, 1.0), (500, 300.0), (42, 42)])
async def test_timeout_seconds_clamped(asked: float, sent: float) -> None:
    got: list[float] = []

    def handler(req: httpx.Request) -> httpx.Response:
        got.append(json.loads(req.content)["timeout_seconds"])
        return httpx.Response(200, json=OK)

    await _call(_client(httpx.MockTransport(handler)), asked)
    assert got == [sent]


async def test_no_incident_omits_key_and_label_only_on_user() -> None:
    bodies: list[dict[str, JsonValue]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(req.content))
        return httpx.Response(200, json=OK)

    c = _client(httpx.MockTransport(handler))
    await c.complete("sdlc_qa", [LLMMessage("system", "s", "lbl")], {}, incident_id=None, timeout_s=5)
    assert "incident_id" not in bodies[0]
    assert bodies[0]["messages"] == [{"role": "system", "content": "s"}]


@pytest.mark.parametrize(
    ("status", "code", "exc"),
    [
        (401, "token_expired", LLMAuthError),
        (403, "", LLMAuthError),
        (429, "rate_limited", LLMRateLimited),
        (404, "unknown_agent", LLMRejected),
        (422, "invalid_schema", LLMRejected),
        (413, "body_too_large", LLMRejected),
        (409, "agent_paused", LLMUnavailable),
        (413, "input_too_large", LLMUnavailable),
        (502, "model_error", LLMUnavailable),
        (502, "invalid_output", LLMUnavailable),
        (503, "no_model", LLMUnavailable),
        (503, "model_down", LLMUnavailable),
        (504, "model_timeout", LLMUnavailable),
        (504, "no_time", LLMUnavailable),
    ],
)
async def test_errors_read_by_code(status: int, code: str, exc: type[LLMError]) -> None:
    c = _client(
        httpx.MockTransport(lambda r: httpx.Response(status, json=_err(code), headers={"Retry-After": "7"}))
    )
    with pytest.raises(exc) as info:
        await _call(c)
    if isinstance(info.value, LLMRateLimited):
        assert info.value.retry_after == 7


async def test_transient_503_retried_with_fresh_token_then_ok() -> None:
    tokens: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        tokens.append(req.headers["authorization"])
        if len(tokens) < 3:
            return httpx.Response(503, json=_err("jwks_unavailable"))
        return httpx.Response(200, json=OK)

    await _call(_client(httpx.MockTransport(handler), max_retries=2))
    assert len(set(tokens)) == 3


async def test_transient_503_exhausted_raises_server_error() -> None:
    c = _client(
        httpx.MockTransport(lambda r: httpx.Response(503, json=_err("store_unavailable"))), max_retries=1
    )
    with pytest.raises(LLMServerError):
        await _call(c)


async def test_unreadable_5xx_body_is_server_error() -> None:
    c = _client(httpx.MockTransport(lambda r: httpx.Response(500, text="boom")), max_retries=0)
    with pytest.raises(LLMServerError):
        await _call(c)


@pytest.mark.parametrize(
    "body", [{"success": True, "data": {"content": "x"}}, {"success": False}, {"success": True, "data": None}]
)
async def test_bad_200_bodies(body: dict[str, JsonValue]) -> None:
    c = _client(httpx.MockTransport(lambda r: httpx.Response(200, json=body)))
    with pytest.raises(LLMError) as info:
        await _call(c)
    assert info.value.code == "bad_reply"


async def test_network_failures_map() -> None:
    def timeout(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("t")

    def down(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("c")

    with pytest.raises(LLMTimeout):
        await _call(_client(httpx.MockTransport(timeout)))
    with pytest.raises(LLMUnreachable):
        await _call(_client(httpx.MockTransport(down)))


async def test_unknown_agent_rejected_locally() -> None:
    c = _client(httpx.MockTransport(lambda r: httpx.Response(200, json=OK)))
    with pytest.raises(ValueError):
        await c.complete("sdlc_tester", [], {}, incident_id=None, timeout_s=5)


def test_agent_keys() -> None:
    assert agent_key_for(Stage.REVIEWER) == "sdlc_reviewer"
    with pytest.raises(ValueError):
        agent_key_for(Stage.PUBLISHER)
