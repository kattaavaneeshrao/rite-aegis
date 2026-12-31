"""Ask Aegis's answer streams as the model writes it (21 Oct), like other AI assistants: each piece
masked like any model output, a secret held back until it is whole; whole at once from a provider
that can't stream."""

import json
from typing import Any

import httpx
import pytest

from app.ai import LLMGateway, Message, StreamUnavailable
from app.ai.models import stand_in
from app.ai.providers import AnthropicProvider, OpenAIProvider, ProviderReply, ProviderRequest
from app.ask.turn import run_turn
from app.settings.model import ModelConfig

KEY = "AKIAIOSFODNN7EXAMPLE"


def config(provider: str = "openai", **changes: Any) -> ModelConfig:
    values: dict[str, Any] = {
        "provider": provider,
        "base_url": "https://api.groq.com/openai/v1",
        "model": "openai/gpt-oss-120b",
        "api_key": "gsk-test",
        "timeout_seconds": 5,
        "answer_timeout_seconds": 10,
        "max_input_chars": 24_000,
        "breaker_failures": 3,
        "breaker_seconds": 60,
    }
    return ModelConfig(**(values | changes))


def sse(*events: str) -> httpx.Response:
    body = "".join(f"data: {e}\n\n" for e in events)
    return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})


def openai_chunk(text: str) -> str:
    return json.dumps({"choices": [{"delta": {"content": text}}]})


async def collect(llm: LLMGateway) -> list[str]:
    return [p async for p in llm.stream_text("ask.answer", [Message.user("Hi")], timeout=5)]


class NoTools:
    async def run(
        self, name: str, arguments: dict[str, object], product: str, environment: str
    ) -> str:
        return ""


async def test_an_openai_compatible_stream_comes_piece_by_piece_and_masked() -> None:
    seen: list[dict[str, Any]] = []

    def server(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        # A secret split across two pieces is masked whole, never shown in part.
        return sse(
            openai_chunk("Two incidents "),
            openai_chunk("are open. The key "),
            openai_chunk(KEY[:8]),
            openai_chunk(KEY[8:] + " leaked."),
            "[DONE]",
        )

    cfg = config()
    llm = LLMGateway(cfg, provider=OpenAIProvider(cfg, transport=httpx.MockTransport(server)))
    pieces = await collect(llm)

    assert pieces[0] == "Two incidents "
    assert len(pieces) > 2
    text = "".join(pieces)
    assert text.startswith("Two incidents are open. The key ")
    assert KEY not in text and not any(KEY[:8] in p for p in pieces)
    assert seen[0]["stream"] is True
    assert seen[0]["messages"][0]["content"].startswith("You are part of RiteAegis")


async def test_anthropics_stream_is_read_from_its_events() -> None:
    def server(request: httpx.Request) -> httpx.Response:
        delta = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hello "}}
        more = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "there."}}
        return sse(
            json.dumps({"type": "message_start"}),
            json.dumps(delta),
            json.dumps(more),
            json.dumps({"type": "message_stop"}),
        )

    cfg = config("anthropic", base_url="https://api.anthropic.com/v1", model="claude-haiku-5-5")
    llm = LLMGateway(cfg, provider=AnthropicProvider(cfg, transport=httpx.MockTransport(server)))
    assert "".join(await collect(llm)) == "Hello there."


async def test_a_refused_stream_says_why() -> None:
    def server(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "Invalid API Key"}})

    cfg = config()
    llm = LLMGateway(cfg, provider=OpenAIProvider(cfg, transport=httpx.MockTransport(server)))
    with pytest.raises(StreamUnavailable) as raised:
        await collect(llm)
    assert raised.value.unavailable.reason == "error_status"
    assert "Invalid API Key" in raised.value.unavailable.detail


async def test_ask_aegis_streams_the_answer_then_gives_it_whole() -> None:
    from app.ai.providers import StubProvider

    provider = StubProvider(
        replies=[
            {"action": "answer", "arguments": {}, "answer": "Say what is open."},
            "Two incidents are open: INC-1 and INC-2.",
        ]
    )
    llm = LLMGateway(stand_in().config, provider=provider)
    events = [
        e
        async for e in run_turn(
            llm,
            NoTools(),
            product="RITESYNC",
            environment="LOCAL_STACK",
            question="What is open?",
            history=[],
            max_steps=2,
            seconds=10,
        )
    ]
    deltas = [e["text"] for e in events if e["type"] == "delta"]
    assert deltas[0] == "Two " and len(deltas) > 3
    assert events[-1] == {
        "type": "answer",
        "text": "Two incidents are open: INC-1 and INC-2.",
        "tools": [],
    }


class WholeOnly:
    """A provider that can't stream."""

    name = "whole"

    def __init__(self, replies: list[dict[str, Any]]) -> None:
        self.replies = replies

    async def complete(self, request: ProviderRequest) -> ProviderReply:
        return ProviderReply(json.dumps(self.replies.pop(0)), "whole")


async def test_a_provider_that_cant_stream_gives_the_answer_whole() -> None:
    provider = WholeOnly(
        [
            {"action": "answer", "arguments": {}, "answer": "Say what is open."},
            {"answer": "One incident is open: INC-7."},
        ]
    )
    llm = LLMGateway(config(), provider=provider)
    events = [
        e
        async for e in run_turn(
            llm,
            NoTools(),
            product="RITESYNC",
            environment="LOCAL_STACK",
            question="What is open?",
            history=[],
            max_steps=2,
            seconds=10,
        )
    ]
    assert [e["type"] for e in events if e["type"] == "delta"] == []
    assert events[-1]["text"] == "One incident is open: INC-7."


MIXED = [
    {"role": "system", "content": "Global rules."},
    {"role": "system", "content": "The agent's own prompt."},
    {"role": "user", "content": "First question"},
    {"role": "system", "content": "A note added after a turn."},
    {"role": "user", "content": "Second question"},
]


async def test_system_messages_go_to_the_model_as_one_first_message_when_streaming() -> None:
    # Qwen on vLLM answers 400 "System message must be at the beginning" to anything else.
    seen: list[dict[str, Any]] = []

    def server(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return sse(openai_chunk("ok"), "[DONE]")

    cfg = config()
    provider = OpenAIProvider(cfg, transport=httpx.MockTransport(server))
    request = ProviderRequest("ask.answer", [dict(m) for m in MIXED], {}, timeout_seconds=5)
    assert "".join([p async for p in provider.stream(request)]) == "ok"

    [body] = seen
    roles = [m["role"] for m in body["messages"]]
    assert roles == ["system", "user", "user"]
    assert body["messages"][0]["content"] == (
        "Global rules.\n\nThe agent's own prompt.\n\nA note added after a turn."
    )
    assert [m["content"] for m in body["messages"][1:]] == ["First question", "Second question"]


async def test_system_messages_go_to_the_model_as_one_first_message_for_whole_answers() -> None:
    seen: list[dict[str, Any]] = []

    def server(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(
            200, json={"choices": [{"message": {"role": "assistant", "content": "{}"}}]}
        )

    cfg = config()
    provider = OpenAIProvider(cfg, transport=httpx.MockTransport(server))
    request = ProviderRequest("detection.classify", [dict(m) for m in MIXED], {}, timeout_seconds=5)
    await provider.complete(request)

    [body] = seen
    assert [m["role"] for m in body["messages"]] == ["system", "user", "user"]
    assert body["messages"][0]["content"].startswith("Global rules.\n\nThe agent's own prompt.")


async def test_a_request_without_a_system_message_is_sent_as_it_is() -> None:
    seen: list[dict[str, Any]] = []

    def server(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return sse(openai_chunk("ok"), "[DONE]")

    cfg = config()
    provider = OpenAIProvider(cfg, transport=httpx.MockTransport(server))
    turns = [{"role": "user", "content": "Hi"}]
    request = ProviderRequest("ask.answer", turns, {}, timeout_seconds=5)
    [p async for p in provider.stream(request)]
    assert seen[0]["messages"] == turns
