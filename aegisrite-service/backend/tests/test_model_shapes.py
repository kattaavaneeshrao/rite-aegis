"""The message shape sent to an OpenAI-compatible model follows what its chat template accepts.

Qwen takes one system message, first; Mistral-style templates need user and assistant turns to
alternate; Gemma-style templates have no system role. The provider starts permissive and steps down
only when the server's 400 is about roles, and remembers the shape that worked."""

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from app.ai.providers import (
    SHAPE_ALTERNATING,
    SHAPE_NO_SYSTEM_ROLE,
    SHAPE_SYSTEM_FIRST,
    OpenAIProvider,
    ProviderRequest,
    _shaped,
)
from app.settings.model import ModelConfig

Rejects = Callable[[list[dict[str, str]]], str | None]

MESSAGES = [
    {"role": "system", "content": "Global rules."},
    {"role": "system", "content": "Agent prompt."},
    {"role": "user", "content": "Question"},
    {"role": "user", "content": "Quoted log data"},
]


def config() -> ModelConfig:
    return ModelConfig(
        provider="openai",
        base_url="http://model.test/v1",
        model="some-model",
        api_key="sk-test-key",
        timeout_seconds=5,
        answer_timeout_seconds=10,
        max_input_chars=24_000,
        breaker_failures=3,
        breaker_seconds=60,
    )


def qwen(messages: list[dict[str, str]]) -> str | None:
    systems = [i for i, m in enumerate(messages) if m["role"] == "system"]
    if systems and systems != [0]:
        return "System message must be at the beginning."
    return None


def mistral(messages: list[dict[str, str]]) -> str | None:
    roles = [m["role"] for m in messages if m["role"] != "system"]
    if any(a == b for a, b in zip(roles, roles[1:], strict=False)):
        return "Conversation roles must alternate user/assistant/user/assistant/..."
    return None


def gemma(messages: list[dict[str, str]]) -> str | None:
    if any(m["role"] == "system" for m in messages):
        return "System role not supported"
    return mistral(messages)


def broken(messages: list[dict[str, str]]) -> str | None:
    return "The model `some-model` does not exist"


class Server:
    def __init__(self, rejects: Rejects, stream: bool = False) -> None:
        self.rejects = rejects
        self.stream = stream
        self.bodies: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.bodies.append(body)
        problem = self.rejects(body["messages"])
        if problem:
            return httpx.Response(400, json={"error": {"message": problem, "code": 400}})
        if self.stream:
            event = json.dumps({"choices": [{"delta": {"content": "ok"}}]})
            return httpx.Response(
                200,
                text=f"data: {event}\n\ndata: [DONE]\n\n",
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(
            200, json={"choices": [{"message": {"role": "assistant", "content": "{}"}}]}
        )


def provider(server: Server) -> OpenAIProvider:
    return OpenAIProvider(config(), transport=httpx.MockTransport(server))


def request() -> ProviderRequest:
    return ProviderRequest("task", [dict(m) for m in MESSAGES], {}, timeout_seconds=5)


def roles(body: dict[str, Any]) -> list[str]:
    return [m["role"] for m in body["messages"]]


async def test_a_qwen_template_gets_one_system_message_first_in_one_request() -> None:
    server = Server(qwen)
    llm = provider(server)
    await llm.complete(request())

    [body] = server.bodies
    assert roles(body) == ["system", "user", "user"]
    assert body["messages"][0]["content"] == "Global rules.\n\nAgent prompt."
    assert llm._shape == SHAPE_SYSTEM_FIRST


async def test_a_template_that_wants_alternating_turns_gets_them_and_it_is_remembered() -> None:
    server = Server(mistral)
    llm = provider(server)
    await llm.complete(request())

    assert [roles(b) for b in server.bodies] == [["system", "user", "user"], ["system", "user"]]
    assert server.bodies[1]["messages"][1]["content"] == "Question\n\nQuoted log data"
    assert llm._shape == SHAPE_ALTERNATING

    await llm.complete(request())  # the next call starts from the shape that worked
    assert len(server.bodies) == 3
    assert roles(server.bodies[2]) == ["system", "user"]


async def test_a_template_without_a_system_role_gets_the_system_text_in_the_first_turn() -> None:
    server = Server(gemma)
    llm = provider(server)
    await llm.complete(request())

    assert [roles(b) for b in server.bodies] == [
        ["system", "user", "user"],
        ["system", "user"],
        ["user"],
    ]
    assert server.bodies[2]["messages"][0]["content"] == (
        "Global rules.\n\nAgent prompt.\n\nQuestion\n\nQuoted log data"
    )
    assert llm._shape == SHAPE_NO_SYSTEM_ROLE


async def test_streaming_adapts_the_same_way() -> None:
    server = Server(gemma, stream=True)
    llm = provider(server)
    pieces = [p async for p in llm.stream(request())]

    assert pieces == ["ok"]
    assert [roles(b) for b in server.bodies][-1] == ["user"]
    assert llm._shape == SHAPE_NO_SYSTEM_ROLE


async def test_a_400_that_is_not_about_roles_is_not_retried_in_another_shape() -> None:
    server = Server(broken)
    llm = provider(server)
    with pytest.raises(httpx.HTTPStatusError):
        await llm.complete(request())

    assert len(server.bodies) == 1
    assert llm._shape == SHAPE_SYSTEM_FIRST


async def test_a_failing_call_does_not_lower_the_remembered_shape() -> None:
    def always_roles(messages: list[dict[str, str]]) -> str | None:
        return "Conversation roles are wrong"

    server = Server(always_roles)
    llm = provider(server)
    with pytest.raises(httpx.HTTPStatusError):
        await llm.complete(request())

    assert len(server.bodies) == 3  # each shape once, then it gives up
    assert llm._shape == SHAPE_SYSTEM_FIRST


def test_shapes_keep_the_content_and_the_order() -> None:
    messages = [
        {"role": "system", "content": "A"},
        {"role": "user", "content": "one"},
        {"role": "assistant", "content": "two"},
        {"role": "system", "content": "B"},
        {"role": "user", "content": "three"},
        {"role": "user", "content": "four"},
    ]
    first = _shaped(messages, SHAPE_SYSTEM_FIRST)
    assert [m["role"] for m in first] == ["system", "user", "assistant", "user", "user"]
    assert first[0]["content"] == "A\n\nB"

    alternating = _shaped(messages, SHAPE_ALTERNATING)
    assert [m["role"] for m in alternating] == ["system", "user", "assistant", "user"]
    assert alternating[-1]["content"] == "three\n\nfour"

    plain = _shaped(messages, SHAPE_NO_SYSTEM_ROLE)
    assert [m["role"] for m in plain] == ["user", "assistant", "user"]
    assert plain[0]["content"] == "A\n\nB\n\none"


def test_shapes_leave_a_conversation_without_system_text_alone() -> None:
    turns = [{"role": "user", "content": "Hi"}, {"role": "assistant", "content": "Hello"}]
    for shape in (SHAPE_SYSTEM_FIRST, SHAPE_ALTERNATING, SHAPE_NO_SYSTEM_ROLE):
        assert _shaped(turns, shape) == turns
