"""The models the gateway can call (decision G13): any OpenAI-compatible endpoint (OpenAI, Groq
and the open-source servers), Azure OpenAI, Anthropic, or the stub.

A provider sends what the gateway prepared and returns the raw text. It raises httpx errors
for transport problems and KeyError, IndexError, TypeError or ValueError for an answer it can't
read; the gateway turns each into `Unavailable`.
"""

import json
import re
from collections import deque
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from app.settings.model import ModelConfig


@dataclass(frozen=True)
class ProviderRequest:
    task: str
    messages: list[dict[str, str]]  # role and content, already redacted
    schema: dict[str, Any]
    timeout_seconds: float
    # The most tokens the model may write; None leaves it to the server (and, for Anthropic, to
    # ANTHROPIC_MAX_TOKENS).
    max_output_tokens: int | None = None


@dataclass(frozen=True)
class ProviderReply:
    text: str
    model: str
    input_tokens: int | None = None
    output_tokens: int | None = None


class Provider(Protocol):
    name: str

    async def complete(self, request: ProviderRequest) -> ProviderReply: ...


AZURE_API_VERSION = "2024-06-01"
ANTHROPIC_VERSION = "2023-06-01"
# Anthropic requires a cap on each answer; a solution draft is the longest Aegis asks for.
ANTHROPIC_MAX_TOKENS = 8192
# The tool an Anthropic model is made to call, whose input is the answer.
ANSWER_TOOL = "answer"


def provider_error(response: httpx.Response, key: str | None) -> str:
    """A model provider's own error message in one short line, or "" if it gave none. OpenAI,
    Groq and Anthropic all put it in error.message. The API key is never echoed."""
    try:
        error = response.json().get("error")
    except ValueError:
        return ""
    message = error.get("message") if isinstance(error, dict) else None
    if not isinstance(message, str) or not message.strip():
        return ""
    if key:
        message = message.replace(key, "…")
    return " ".join(message.split())[:200]


def _tool_use_failed(response: httpx.Response) -> str | None:
    """What the model wrote, when a server refused a native tool call Aegis didn't declare (Groq
    answers 400 tool_use_failed, with it in failed_generation); None for any other answer."""
    if response.status_code != 400:
        return None
    try:
        error = response.json().get("error")
    except ValueError:
        return None
    if not isinstance(error, dict) or error.get("code") != "tool_use_failed":
        return None
    generation = error.get("failed_generation")
    return generation if isinstance(generation, str) else ""


def _json_objects(text: str) -> list[Any]:
    found: list[Any] = []
    decoder = json.JSONDecoder()
    at = text.find("{")
    while at != -1:
        try:
            value, end = decoder.raw_decode(text, at)
        except ValueError:
            at = text.find("{", at + 1)
            continue
        found.append(value)
        at = text.find("{", end)
    return found


def tool_call_as_choice(generation: str, schema: dict[str, Any]) -> dict[str, Any] | None:
    """A native tool call read as the answer, where the schema asks the model to choose one: an
    `action` enum and its `arguments` (Ask Aegis). Some models (gpt-oss) call a listed tool
    natively instead of naming it in their JSON. None unless it names one of the actions."""
    properties = schema.get("properties") or {}
    actions = (properties.get("action") or {}).get("enum") or []
    if not actions or "arguments" not in properties:
        return None
    name: str | None = None
    arguments: Any = {}
    for value in _json_objects(generation):
        if isinstance(value, dict) and isinstance(value.get("name"), str):
            name = value["name"]
            arguments = value.get("arguments", value.get("parameters", {}))
            break
    if name is None:
        # "to=functions.open_incidents ... {...}": the first action named, and the arguments
        # that follow it.
        named = [a for a in actions if a in generation]
        if not named:
            return None
        name = max(named, key=len)
        after = generation[generation.find(name) + len(name) :]
        objects = [o for o in _json_objects(after) if isinstance(o, dict)]
        arguments = objects[0] if objects else {}
    name = name.removeprefix("functions.")
    if name not in actions:
        return None
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments) if arguments.strip() else {}
        except ValueError:
            arguments = {}
    choice: dict[str, Any] = {
        "action": name,
        "arguments": arguments if isinstance(arguments, dict) else {},
    }
    empty = {"string": "", "array": [], "object": {}}
    for key in schema.get("required", []):
        if key not in choice:
            choice[key] = empty.get(str((properties.get(key) or {}).get("type")))
    return choice


def _refused_temperature(response: httpx.Response) -> bool:
    """Some models (OpenAI's reasoning models) take only their default temperature."""
    return response.status_code == 400 and "temperature" in response.text


def _system_first(messages: list[dict[str, str]]) -> list[dict[str, str]]:
    """The messages with every system message joined, in order, into one at the start.

    Open-source chat templates (Qwen on vLLM, behind LiteLLM) accept a single system message and
    only first: with the gateway's global prompt followed by an agent's own, or a system message
    after a turn, they answer 400 "System message must be at the beginning". Other messages keep
    their order."""
    system = [m["content"] for m in messages if m["role"] == "system"]
    if not system:
        return messages
    rest = [m for m in messages if m["role"] != "system"]
    return [{"role": "system", "content": "\n\n".join(system)}, *rest]


# How the messages are shaped for an OpenAI-compatible server, from the most to the least
# permissive. Chat templates differ (Qwen: one system message, first; Mistral: user and assistant
# turns strictly alternating; Gemma: no system role at all), and a server says so with a 400. The
# provider starts at the first shape and steps down only when the server complains about roles,
# then remembers the shape that worked for the model it is set up for.
SHAPE_SYSTEM_FIRST = 0
SHAPE_ALTERNATING = 1
SHAPE_NO_SYSTEM_ROLE = 2
_LAST_SHAPE = SHAPE_NO_SYSTEM_ROLE

_ROLE_TROUBLE = re.compile(
    r"system|role|alternat|consecutive|conversation|chat.?template|jinja", re.IGNORECASE
)


def _wants_completion_tokens(response: httpx.Response) -> bool:
    """A 400 saying the model takes `max_completion_tokens`, not `max_tokens` (OpenAI's newer
    models)."""
    return response.status_code == 400 and "max_completion_tokens" in response.text


def _role_trouble(response: httpx.Response) -> bool:
    """A 400 that is about the shape of the conversation, not about temperature or the schema."""
    return (
        response.status_code == 400
        and not _refused_temperature(response)
        and _ROLE_TROUBLE.search(response.text) is not None
    )


def _shaped(messages: list[dict[str, str]], shape: int) -> list[dict[str, str]]:
    """The messages as the server's chat template takes them (see SHAPE_*): always one system
    message at the start; from SHAPE_ALTERNATING turns in a row from one side are joined; with
    SHAPE_NO_SYSTEM_ROLE the system text goes at the top of the first user turn instead."""
    shaped = _system_first(messages)
    if shape >= SHAPE_ALTERNATING:
        joined: list[dict[str, str]] = []
        for message in shaped:
            if joined and joined[-1]["role"] == message["role"] != "system":
                text = f"{joined[-1]['content']}\n\n{message['content']}"
                joined[-1] = {"role": message["role"], "content": text}
            else:
                joined.append(dict(message))
        shaped = joined
    if shape >= SHAPE_NO_SYSTEM_ROLE and shaped and shaped[0]["role"] == "system":
        system, rest = shaped[0]["content"], shaped[1:]
        if rest and rest[0]["role"] == "user":
            rest[0] = {"role": "user", "content": f"{system}\n\n{rest[0]['content']}"}
            return rest
        return [{"role": "user", "content": system}, *rest]
    return shaped


class OpenAIProvider:
    """POST <base_url>/chat/completions with a JSON-schema response format. Works with vLLM,
    OpenAI, Groq and other compatible servers, and with an Azure OpenAI deployment (its base URL
    is the deployment's, the key goes in `api-key`, and the API version is a query parameter)."""

    def __init__(
        self, config: ModelConfig, *, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self.config = config
        self.name: str = config.provider
        self._transport = transport
        # Set once the model refuses temperature 0; it is then left at the model's default.
        self._default_temperature = False
        # The message shape (SHAPE_*) this model's chat template accepted; it only moves down,
        # and only after a request in the lower shape succeeded.
        self._shape = SHAPE_SYSTEM_FIRST

    def _auth(self) -> tuple[dict[str, str], dict[str, str]]:
        headers: dict[str, str] = {}
        params: dict[str, str] = {}
        key = self.config.api_key
        if self.config.provider == "azure":
            params["api-version"] = AZURE_API_VERSION
            if key:
                headers["api-key"] = key
        elif key:
            headers["Authorization"] = f"Bearer {key}"
        return headers, params

    async def complete(self, request: ProviderRequest) -> ProviderReply:
        headers, params = self._auth()
        shape = self._shape
        body: dict[str, Any] = {
            "model": self.config.model,
            "messages": _shaped(request.messages, shape),
        }
        if not self._default_temperature:
            body["temperature"] = 0
        if request.max_output_tokens is not None:
            body["max_tokens"] = request.max_output_tokens
        # Open-source servers differ in what they accept (story M-05): a JSON schema, plain
        # JSON mode, or nothing (the prompt says what to answer). The gateway checks the answer
        # against the schema whichever it is.
        if self.config.structured_output == "json_schema":
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": re.sub(r"[^A-Za-z0-9_-]", "_", request.task)[:64],
                    "schema": request.schema,
                },
            }
        elif self.config.structured_output == "json_object":
            body["response_format"] = {"type": "json_object"}
        async with httpx.AsyncClient(
            base_url=self.config.base_url,
            timeout=request.timeout_seconds,
            transport=self._transport,
        ) as client:
            while True:
                response = await client.post(
                    "/chat/completions", json=body, headers=headers, params=params
                )
                if "temperature" in body and _refused_temperature(response):
                    self._default_temperature = True
                    del body["temperature"]
                elif "max_tokens" in body and _wants_completion_tokens(response):
                    body["max_completion_tokens"] = body.pop("max_tokens")
                elif _role_trouble(response) and shape < _LAST_SHAPE:
                    shape += 1
                    body["messages"] = _shaped(request.messages, shape)
                else:
                    break
            if response.status_code < 400:
                self._shape = max(self._shape, shape)
        generation = _tool_use_failed(response)
        if generation is not None:
            choice = tool_call_as_choice(generation, request.schema)
            if choice is not None:
                # The gateway checks it against the schema like any answer.
                return ProviderReply(text=json.dumps(choice), model=self.config.model)
        response.raise_for_status()
        data = response.json()
        text = data["choices"][0]["message"]["content"]
        if not isinstance(text, str):
            raise TypeError("the answer has no text content")
        usage = data.get("usage") or {}
        return ProviderReply(
            text=text,
            model=str(data.get("model") or self.config.model),
            input_tokens=usage.get("prompt_tokens"),
            output_tokens=usage.get("completion_tokens"),
        )

    async def stream(self, request: ProviderRequest) -> AsyncIterator[str]:
        """The answer as plain text, piece by piece as the model writes it (server-sent
        events, `stream: true`), for an answer a person watches being written."""
        headers, params = self._auth()
        shape = self._shape
        body: dict[str, Any] = {
            "model": self.config.model,
            "messages": _shaped(request.messages, shape),
            "stream": True,
        }
        async with httpx.AsyncClient(
            base_url=self.config.base_url,
            timeout=request.timeout_seconds,
            transport=self._transport,
        ) as client:
            while True:
                if not self._default_temperature:
                    body["temperature"] = 0
                async with client.stream(
                    "POST", "/chat/completions", json=body, headers=headers, params=params
                ) as response:
                    if response.status_code >= 400:
                        await response.aread()
                        if "temperature" in body and _refused_temperature(response):
                            self._default_temperature = True
                            del body["temperature"]
                            continue
                        if _role_trouble(response) and shape < _LAST_SHAPE:
                            shape += 1
                            body["messages"] = _shaped(request.messages, shape)
                            continue
                        response.raise_for_status()
                    self._shape = max(self._shape, shape)
                    async for line in response.aiter_lines():
                        data = (
                            line.removeprefix("data:").strip() if line.startswith("data:") else ""
                        )
                        if not data:
                            continue
                        if data == "[DONE]":
                            return
                        choices = json.loads(data).get("choices") or []
                        piece = (choices[0].get("delta") or {}).get("content") if choices else None
                        if isinstance(piece, str) and piece:
                            yield piece
                    return


def _anthropic_turns(messages: list[dict[str, str]]) -> tuple[str, list[dict[str, str]]]:
    """The system turns joined, and the rest with turns in a row from one side joined."""
    system = [m["content"] for m in messages if m["role"] == "system"]
    turns: list[dict[str, str]] = []
    for message in messages:
        if message["role"] == "system":
            continue
        if turns and turns[-1]["role"] == message["role"]:
            joined = f"{turns[-1]['content']}\n\n{message['content']}"
            turns[-1] = {"role": message["role"], "content": joined}
        else:
            turns.append({"role": message["role"], "content": message["content"]})
    return "\n\n".join(system), turns


class AnthropicProvider:
    """POST <base_url>/messages, Anthropic's Messages API. The system turns go in `system`, and
    turns in a row from one side are joined. For a structured answer the model is made to call
    one tool whose input schema is the answer's, and the tool's input is the answer; with
    `prompt` it answers in text, as the gateway's instructions say."""

    name = "anthropic"

    def __init__(
        self, config: ModelConfig, *, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self.config = config
        self._transport = transport
        self._default_temperature = False

    async def complete(self, request: ProviderRequest) -> ProviderReply:
        headers = {"anthropic-version": ANTHROPIC_VERSION}
        if self.config.api_key:
            headers["x-api-key"] = self.config.api_key
        system, turns = _anthropic_turns(request.messages)
        body: dict[str, Any] = {
            "model": self.config.model,
            "max_tokens": min(
                request.max_output_tokens or ANTHROPIC_MAX_TOKENS, ANTHROPIC_MAX_TOKENS
            ),
            "messages": turns,
        }
        if system:
            body["system"] = system
        if not self._default_temperature:
            body["temperature"] = 0
        # A tool's input is always an object, so any other answer is wrapped in one.
        wrapped = request.schema.get("type") != "object"
        if self.config.structured_output != "prompt":
            schema = (
                {"type": "object", "properties": {"answer": request.schema}, "required": ["answer"]}
                if wrapped
                else request.schema
            )
            body["tools"] = [
                {"name": ANSWER_TOOL, "description": "Give your answer.", "input_schema": schema}
            ]
            body["tool_choice"] = {"type": "tool", "name": ANSWER_TOOL}
        async with httpx.AsyncClient(
            base_url=self.config.base_url,
            timeout=request.timeout_seconds,
            transport=self._transport,
        ) as client:
            response = await client.post("/messages", json=body, headers=headers)
            if "temperature" in body and _refused_temperature(response):
                self._default_temperature = True
                del body["temperature"]
                response = await client.post("/messages", json=body, headers=headers)
        response.raise_for_status()
        data = response.json()
        blocks = data["content"]
        used = next((b for b in blocks if b.get("type") == "tool_use"), None)
        if used is not None:
            text = json.dumps(used["input"]["answer"] if wrapped else used["input"])
        else:
            text = "".join(b["text"] for b in blocks if b.get("type") == "text")
            if not text:
                raise ValueError("the answer has no text content")
        usage = data.get("usage") or {}
        return ProviderReply(
            text=text,
            model=str(data.get("model") or self.config.model),
            input_tokens=usage.get("input_tokens"),
            output_tokens=usage.get("output_tokens"),
        )

    async def stream(self, request: ProviderRequest) -> AsyncIterator[str]:
        """The answer as plain text, piece by piece as the model writes it (server-sent
        events, `stream: true`), for an answer a person watches being written."""
        headers = {"anthropic-version": ANTHROPIC_VERSION}
        if self.config.api_key:
            headers["x-api-key"] = self.config.api_key
        system, turns = _anthropic_turns(request.messages)
        body: dict[str, Any] = {
            "model": self.config.model,
            "max_tokens": ANTHROPIC_MAX_TOKENS,
            "messages": turns,
            "stream": True,
        }
        if system:
            body["system"] = system
        async with httpx.AsyncClient(
            base_url=self.config.base_url,
            timeout=request.timeout_seconds,
            transport=self._transport,
        ) as client:
            for attempt in (1, 2):
                if not self._default_temperature:
                    body["temperature"] = 0
                async with client.stream(
                    "POST", "/messages", json=body, headers=headers
                ) as response:
                    if response.status_code >= 400:
                        await response.aread()
                        if (
                            attempt == 1
                            and "temperature" in body
                            and _refused_temperature(response)
                        ):
                            self._default_temperature = True
                            del body["temperature"]
                            continue
                        response.raise_for_status()
                    async for line in response.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        event = json.loads(line.removeprefix("data:").strip())
                        if event.get("type") == "error":
                            raise ValueError(str((event.get("error") or {}).get("message")))
                        delta = event.get("delta") or {}
                        if event.get("type") == "content_block_delta" and delta.get("text"):
                            yield str(delta["text"])
                        elif event.get("type") == "message_stop":
                            return
                    return


class StubProvider:
    """A deterministic stand-in until the model endpoint is given (D4), and for tests.

    It answers with `replies` in order (an object, or a string sent as it is), then with the
    task's responder when one is given (a deterministic stand-in answer, e.g. the Detection
    agent's), then with the smallest value that matches the schema. It keeps the last requests
    it was sent.
    """

    name = "stub"

    def __init__(
        self,
        replies: list[Any] | None = None,
        *,
        responders: dict[str, Callable[[ProviderRequest], Any]] | None = None,
    ) -> None:
        self.replies = list(replies or [])
        self.responders = dict(responders or {})
        self.requests: deque[ProviderRequest] = deque(maxlen=50)

    async def complete(self, request: ProviderRequest) -> ProviderReply:
        self.requests.append(request)
        if self.replies:
            value = self.replies.pop(0)
        elif request.task in self.responders:
            value = self.responders[request.task](request)
        else:
            value = example(request.schema)
        text = value if isinstance(value, str) else json.dumps(value)
        sent = sum(len(m["content"]) for m in request.messages)
        return ProviderReply(text, "stub", input_tokens=sent // 4, output_tokens=len(text) // 4)

    async def stream(self, request: ProviderRequest) -> AsyncIterator[str]:
        """The reply's text a word at a time, as a model writes it; a reply object's `answer`."""
        reply = await self.complete(request)
        try:
            value = json.loads(reply.text)
        except ValueError:
            value = reply.text
        text = str(value.get("answer", "")) if isinstance(value, dict) else str(value)
        for word in re.findall(r"\S+\s*", text):
            yield word


def example(schema: dict[str, Any]) -> Any:
    """The smallest value that matches a plain JSON schema: required properties only, the
    first enum value, minimum lengths and bounds."""
    if "const" in schema:
        return schema["const"]
    if "enum" in schema:
        return schema["enum"][0]
    for key in ("anyOf", "oneOf"):
        if key in schema:
            return example(schema[key][0])
    kind = schema.get("type", "object")
    if isinstance(kind, list):
        kind = next((k for k in kind if k != "null"), "null")
    if kind == "object":
        properties = schema.get("properties", {})
        return {name: example(properties.get(name, {})) for name in schema.get("required", [])}
    if kind == "array":
        return [example(schema.get("items", {})) for _ in range(schema.get("minItems", 0))]
    if kind == "string":
        return "stub".ljust(schema.get("minLength", 0), "-")[: schema.get("maxLength", 4096)]
    if kind in ("number", "integer"):
        if "minimum" in schema:
            return schema["minimum"]
        if "exclusiveMinimum" in schema:
            return schema["exclusiveMinimum"] + (1 if kind == "integer" else 0.5)
        return 0
    if kind == "boolean":
        return False
    return None
