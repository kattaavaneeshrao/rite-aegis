"""AI models, set up by an Admin in the console and chosen per agent (story M-05): open-source
model servers (vLLM, Ollama, TGI, LM Studio / llama.cpp), OpenAI, Anthropic, Groq,
OpenAI-compatible, Azure OpenAI;
tested before they are saved; only the agents that call a model have one."""

import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai import models as ai
from app.ai.gateway import Completion, LLMGateway, Message, Unavailable
from app.ai.providers import AnthropicProvider, OpenAIProvider
from app.api.v1.maps import get_secret_box, get_tester
from app.integrations.secrets import SecretBox
from app.integrations.testers import ConnectionTester
from app.main import app
from app.settings.model import ModelConfig
from tests.helpers import auth_headers

SCHEMA = {
    "type": "object",
    "properties": {"status": {"type": "string", "enum": ["ok"]}},
    "required": ["status"],
    "additionalProperties": False,
}


def config(**changes: Any) -> ModelConfig:
    values: dict[str, Any] = {
        "provider": "openai",
        "base_url": "http://ollama-host:11434/v1",
        "model": "qwen3:32b",
        "api_key": None,
        "timeout_seconds": 5,
        "answer_timeout_seconds": 5,
        "max_input_chars": 24_000,
        "breaker_failures": 3,
        "breaker_seconds": 60,
    }
    return ModelConfig(**(values | changes))


def data(**changes: Any) -> ai.ModelIn:
    values: dict[str, Any] = {
        "name": "Local Qwen",
        "kind": "Ollama",
        "base_url": "https://ollama.example.com/v1",
        "model": "qwen3:32b",
        "timeout_seconds": 20,
        "answer_timeout_seconds": 40,
        "max_input_chars": 24_000,
    }
    return ai.ModelIn(**(values | changes))


# --- Kinds and checks ---


def test_open_source_model_servers_come_first() -> None:
    open_source = [k.label for k in ai.KIND_LIST if k.family == "open_source"]
    assert open_source == ["vLLM", "Ollama", "Hugging Face TGI", "LM Studio / llama.cpp"]
    assert [k.family for k in ai.KIND_LIST[:4]] == ["open_source"] * 4
    ollama = ai.KIND_BY_LABEL["Ollama"]
    assert (ollama.provider, ollama.url_placeholder) == ("openai", "http://ollama-host:11434/v1")


def test_openai_anthropic_and_groq_are_hosted_kinds() -> None:
    hosted = {k.label: k for k in ai.KIND_LIST if k.family == "hosted"}
    assert list(hosted) == ["OpenAI", "Anthropic", "Groq", "OpenAI-compatible", "Azure OpenAI"]
    assert (hosted["Anthropic"].provider, hosted["Anthropic"].url_placeholder) == (
        "anthropic",
        "https://api.anthropic.com/v1",
    )
    # Groq takes a JSON schema on some of its models only.
    groq = hosted["Groq"]
    assert (groq.provider, groq.structured_output) == ("openai", "json_object")
    assert groq.url_placeholder == "https://api.groq.com/openai/v1"
    assert ai.problems(data(kind="Anthropic", base_url="https://api.anthropic.com/v1")) == []


def test_settings_are_checked_before_anything_is_called() -> None:
    assert ai.problems(data()) == []
    assert ai.problems(data(kind="Llamafile")) == [f"Kind: one of {', '.join(ai.KINDS)}"]
    assert "Model: fill it in" in ai.problems(data(model=""))
    # A self-hosted server on plain http needs its host allowed (Governance, Plain-http hosts).
    [http] = ai.problems(data(base_url="http://gpu-box:11434/v1"))
    assert http.startswith("Base URL:")
    assert "Timeout for whole answers: at least the timeout" in ai.problems(
        data(timeout_seconds=50, answer_timeout_seconds=40)
    )


def test_an_admin_chooses_only_real_model_servers() -> None:
    # Canned answers are for the tests and offline evaluations, never a kind on offer.
    assert ai.STAND_IN not in [k.label for k in ai.KIND_LIST]
    assert {k.family for k in ai.KIND_LIST} == {"open_source", "hosted"}
    assert ai.problems(data(kind=ai.STAND_IN, base_url="", model="")) == [
        "Base URL: fill it in",
        "Model: fill it in",
    ]


# --- How each kind of server is called ---


async def call(cfg: ModelConfig) -> tuple[dict[str, Any], httpx.Request]:
    seen: list[httpx.Request] = []

    def server(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        reply = {"choices": [{"message": {"content": json.dumps({"status": "ok"})}}]}
        return httpx.Response(200, json=reply)

    llm = LLMGateway(cfg, provider=OpenAIProvider(cfg, transport=httpx.MockTransport(server)))
    result = await llm.complete_structured(
        "gateway.check", [Message.system("Say ok.")], SCHEMA, timeout=5
    )
    assert isinstance(result, Completion) and result.value == {"status": "ok"}
    return json.loads(seen[0].content), seen[0]


async def test_an_open_source_server_is_asked_in_the_way_it_understands() -> None:
    schema_body, _ = await call(config())
    assert schema_body["response_format"]["type"] == "json_schema"

    json_mode, _ = await call(config(structured_output="json_object"))
    assert json_mode["response_format"] == {"type": "json_object"}
    assert "matches this JSON schema" in json_mode["messages"][-1]["content"]

    prompt_only, _ = await call(config(structured_output="prompt"))
    assert "response_format" not in prompt_only
    last = prompt_only["messages"][-1]
    assert last["role"] == "user" and '"required": ["status"]' in last["content"]


async def test_azure_takes_its_key_and_version_its_own_way() -> None:
    _, request = await call(
        config(provider="azure", base_url="https://r.openai.azure.com/d", api_key="az-key")
    )
    assert request.headers["api-key"] == "az-key" and "authorization" not in request.headers
    assert request.url.params["api-version"] == "2024-06-01"


async def test_a_model_that_refuses_temperature_zero_is_asked_again_without_it() -> None:
    # OpenAI's reasoning models take only their default temperature.
    bodies: list[dict[str, Any]] = []

    def server(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if "temperature" in body:
            error = {"message": "Unsupported value: 'temperature' does not support 0"}
            return httpx.Response(400, json={"error": error})
        reply = {"choices": [{"message": {"content": json.dumps({"status": "ok"})}}]}
        return httpx.Response(200, json=reply)

    cfg = config(base_url="https://api.openai.com/v1", model="o4-mini", api_key="sk-x")
    llm = LLMGateway(cfg, provider=OpenAIProvider(cfg, transport=httpx.MockTransport(server)))
    for _ in range(2):
        result = await llm.complete_structured("gateway.check", [Message.user("x")], SCHEMA, 5)
        assert isinstance(result, Completion) and result.value == {"status": "ok"}
    # Refused once; after that it is never sent.
    assert ["temperature" in b for b in bodies] == [True, False, False]


ASK_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["action", "arguments", "answer"],
    "properties": {
        "action": {"type": "string", "enum": ["open_incidents", "log_patterns", "answer"]},
        "arguments": {"type": "object"},
        "answer": {"type": "string"},
    },
}


def refused_tool_call(generation: str) -> httpx.Response:
    # What Groq answers when gpt-oss calls a listed tool natively instead of naming it.
    error = {
        "message": "Tool choice is none, but model called a tool",
        "type": "invalid_request_error",
        "code": "tool_use_failed",
        "failed_generation": generation,
    }
    return httpx.Response(400, json={"error": error})


@pytest.mark.parametrize(
    ("generation", "choice"),
    [
        ('{"name": "open_incidents", "arguments": {}}', ("open_incidents", {})),
        (
            'to=functions.log_patterns <|constrain|>json<|message|>{"component": "loader"}',
            ("log_patterns", {"component": "loader"}),
        ),
    ],
)
async def test_a_native_tool_call_is_read_as_the_tool_chosen(
    generation: str, choice: tuple[str, dict[str, Any]]
) -> None:
    cfg = config(base_url="https://api.groq.com/openai/v1", model="openai/gpt-oss-120b")
    transport = httpx.MockTransport(lambda request: refused_tool_call(generation))
    llm = LLMGateway(cfg, provider=OpenAIProvider(cfg, transport=transport))
    result = await llm.complete_structured(
        "ask.step", [Message.user("Any incidents?")], ASK_SCHEMA, 5
    )
    assert isinstance(result, Completion)
    assert result.value == {"action": choice[0], "arguments": choice[1], "answer": ""}


async def test_a_native_call_to_a_tool_not_on_offer_still_fails() -> None:
    cfg = config(base_url="https://api.groq.com/openai/v1", model="openai/gpt-oss-120b")
    transport = httpx.MockTransport(
        lambda request: refused_tool_call('{"name": "browser_search", "arguments": {}}')
    )
    llm = LLMGateway(cfg, provider=OpenAIProvider(cfg, transport=transport))
    result = await llm.complete_structured(
        "ask.step", [Message.user("Any incidents?")], ASK_SCHEMA, 5
    )
    assert isinstance(result, Unavailable) and result.reason == "error_status"
    assert "model called a tool" in result.detail


def anthropic_config(**changes: Any) -> ModelConfig:
    return config(
        provider="anthropic",
        base_url="https://api.anthropic.com/v1",
        model="claude-sonnet-5-5",
        api_key="sk-ant-test",
        **changes,
    )


async def anthropic_call(
    cfg: ModelConfig, reply: dict[str, Any], schema: dict[str, Any] = SCHEMA
) -> tuple[Any, dict[str, Any], httpx.Request]:
    seen: list[httpx.Request] = []

    def server(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=reply)

    llm = LLMGateway(cfg, provider=AnthropicProvider(cfg, transport=httpx.MockTransport(server)))
    turns = [Message.system("Say ok."), Message.user("First."), Message.data("lines", "a b")]
    result = await llm.complete_structured("gateway.check", turns, schema, timeout=5)
    return result, json.loads(seen[0].content), seen[0]


async def test_anthropic_is_made_to_answer_through_one_tool() -> None:
    reply = {
        "model": "claude-sonnet-5-5",
        "content": [{"type": "tool_use", "id": "t1", "name": "answer", "input": {"status": "ok"}}],
        "usage": {"input_tokens": 120, "output_tokens": 9},
    }
    result, body, request = await anthropic_call(anthropic_config(), reply)

    assert isinstance(result, Completion) and result.value == {"status": "ok"}
    assert (result.model, result.input_tokens, result.output_tokens) == (
        "claude-sonnet-5-5",
        120,
        9,
    )
    assert str(request.url) == "https://api.anthropic.com/v1/messages"
    assert request.headers["x-api-key"] == "sk-ant-test" and "authorization" not in request.headers
    assert request.headers["anthropic-version"] == "2023-06-01"
    # The system turn goes on its own; the user turns in a row become one.
    # The global prompt, then the call's own system turn, as one system text.
    assert body["system"].startswith("You are part of RiteAegis")
    assert body["system"].endswith(chr(10) * 2 + "Say ok.")
    [turn] = body["messages"]
    assert turn["role"] == "user" and turn["content"].startswith("First.\n\n")
    assert body["tools"] == [
        {"name": "answer", "description": "Give your answer.", "input_schema": SCHEMA}
    ]
    assert body["tool_choice"] == {"type": "tool", "name": "answer"}
    assert body["max_tokens"] > 0 and body["temperature"] == 0


async def test_anthropic_wraps_an_answer_that_is_not_an_object() -> None:
    listed = {"type": "array", "items": {"type": "string"}, "minItems": 1}
    reply = {"content": [{"type": "tool_use", "name": "answer", "input": {"answer": ["a"]}}]}
    result, body, _ = await anthropic_call(anthropic_config(), reply, listed)

    assert isinstance(result, Completion) and result.value == ["a"]
    assert body["tools"][0]["input_schema"]["properties"] == {"answer": listed}


async def test_anthropic_in_prompt_mode_answers_in_text() -> None:
    reply = {"content": [{"type": "text", "text": json.dumps({"status": "ok"})}]}
    result, body, _ = await anthropic_call(anthropic_config(structured_output="prompt"), reply)

    assert isinstance(result, Completion) and result.value == {"status": "ok"}
    assert "tools" not in body and "tool_choice" not in body


async def test_an_agent_with_no_model_gets_its_fallback_at_once() -> None:
    llm = LLMGateway(ai.no_model("No AI model is linked to the Detect agent"))
    result = await llm.complete_structured("detection.classify", [Message.user("x")], SCHEMA, 5)
    assert isinstance(result, Unavailable)
    assert (result.reason, result.detail) == (
        "no_model",
        "No AI model is linked to the Detect agent",
    )
    assert not llm.breaker.open  # not an outage


# --- The console, against PostgreSQL ---


def model_server(answer: int = 200) -> ConnectionTester:
    def server(request: httpx.Request) -> httpx.Response:
        if answer != 200:
            return httpx.Response(answer)
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    return ConnectionTester(transport=httpx.MockTransport(server), resolve=lambda host: None)


@pytest.fixture
def box() -> Iterator[SecretBox]:
    sealed = SecretBox(Fernet.generate_key())
    app.dependency_overrides[get_secret_box] = lambda: sealed
    app.dependency_overrides[get_tester] = lambda: model_server()
    try:
        yield sealed
    finally:
        app.dependency_overrides.pop(get_secret_box, None)
        app.dependency_overrides.pop(get_tester, None)


BODY = {
    "name": "Local Qwen",
    "kind": "Ollama",
    "base_url": "https://ollama.example.com/v1",
    "model": "qwen3:32b",
    "timeout_seconds": 20,
    "answer_timeout_seconds": 40,
    "max_input_chars": 24000,
    "api_key": "ollama-proxy-key-9f31",
    "reason": "Use our own Qwen",
}


async def test_an_admin_adds_an_open_source_model_and_links_an_agent(
    db_client: AsyncClient, box: SecretBox, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    admin = await auth_headers(db_client, "Admin")
    added = await db_client.post("/api/v1/ai-models", json=BODY, headers=admin)
    assert added.status_code == 201, added.text
    model = added.json()["data"]["model"]
    assert "ollama-proxy-key-9f31" not in added.text
    assert (model["family"], model["api_key"], model["structured_output"]) == (
        "open_source",
        {"set": True, "hint": "9f31"},
        "json_schema",
    )

    linked = await db_client.post(
        "/api/v1/agents/detect:set-model",
        json={"model_id": model["id"], "reason": "Detection on our own Qwen"},
        headers=admin,
    )
    assert (linked.json()["data"]["ai_model"], linked.json()["data"]["uses_model"]) == (
        "Local Qwen",
        True,
    )
    gateways = ai.ModelGateways(session_factory, lambda: box)
    llm = await gateways.for_agent("detect")
    assert (llm.config.name, llm.config.model, llm.config.api_key) == (
        "Local Qwen",
        "qwen3:32b",
        "ollama-proxy-key-9f31",
    )

    in_use = await db_client.post(
        f"/api/v1/ai-models/{model['id']}:delete", json={"reason": "Tidy up"}, headers=admin
    )
    assert (in_use.status_code, in_use.json()["error"]["code"]) == (409, "MODEL_IN_USE")


async def test_a_model_that_doesnt_answer_is_not_saved(
    db_client: AsyncClient, box: SecretBox
) -> None:
    app.dependency_overrides[get_tester] = lambda: model_server(401)
    admin = await auth_headers(db_client, "Admin")
    refused = await db_client.post("/api/v1/ai-models", json=BODY, headers=admin)
    assert (refused.status_code, refused.json()["error"]["code"]) == (409, "MODEL_TEST_FAILED")
    names = [
        m["name"] for m in (await db_client.get("/api/v1/ai-models", headers=admin)).json()["data"]
    ]
    assert "Local Qwen" not in names


async def test_only_agents_that_call_a_model_have_one(
    db_client: AsyncClient, box: SecretBox
) -> None:
    admin = await auth_headers(db_client, "Admin")
    agents = {
        a["key"]: a for a in (await db_client.get("/api/v1/agents", headers=admin)).json()["data"]
    }
    assert {k for k, a in agents.items() if a["uses_model"]} == {
        "detect",
        "diagnose",
        "planning",  # whether a plan fits the incident (story R-01)
        "assistant",  # Ask Aegis, the health commentary and shift reports (19 Oct)
        "verify",  # planned (B6), but already one that uses a model
        "oversight",  # reviews decisions with a model (B7), unlinked until then
        "audit",  # the periodic review of decisions (B7); the hourly chain check needs no model
        # The SDLC Service's four stage agents (0058): linked here, called from that service.
        "sdlc_planner",
        "sdlc_pre_qa",
        "sdlc_coder",
        "sdlc_reviewer",
        "sdlc_post_qa",
    }
    assert agents["detect"]["ai_model"] == "Stand-in (stub)"  # seeded, replaced in the console
    refused = await db_client.post(
        "/api/v1/agents/coding:set-model",
        json={"model_id": None, "reason": "Try"},
        headers=admin,
    )
    assert (refused.status_code, refused.json()["error"]["code"]) == (422, "AGENT_HAS_NO_MODEL")

    operator = await auth_headers(db_client, "Operator")
    assert (
        await db_client.post("/api/v1/ai-models", json=BODY, headers=operator)
    ).status_code == 403


async def test_a_saved_api_key_is_not_sent_to_a_new_address(
    db_client: AsyncClient, box: SecretBox
) -> None:
    admin = await auth_headers(db_client, "Admin")
    added = await db_client.post("/api/v1/ai-models", json=BODY, headers=admin)
    model_id = added.json()["data"]["model"]["id"]
    seen: list[httpx.Request] = []

    def spy(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    app.dependency_overrides[get_tester] = lambda: ConnectionTester(
        transport=httpx.MockTransport(spy), resolve=lambda host: None
    )
    moved = {k: v for k, v in BODY.items() if k != "api_key"}
    moved["base_url"] = "https://attacker.example/v1"

    refused = await db_client.put(f"/api/v1/ai-models/{model_id}", json=moved, headers=admin)
    assert (refused.status_code, refused.json()["error"]["code"]) == (
        422,
        "MODEL_KEY_NEEDS_REENTRY",
    )
    assert seen == []  # nothing was called, so the key went nowhere

    # Same origin (another path), key kept: allowed. A new address with a new key: allowed.
    same = {**moved, "base_url": "https://ollama.example.com/other"}
    assert (
        await db_client.put(f"/api/v1/ai-models/{model_id}", json=same, headers=admin)
    ).status_code == 200
    fresh = {**moved, "api_key": "a-new-key-1234"}
    assert (
        await db_client.put(f"/api/v1/ai-models/{model_id}", json=fresh, headers=admin)
    ).status_code == 200
    assert seen[-1].url.host == "attacker.example"
