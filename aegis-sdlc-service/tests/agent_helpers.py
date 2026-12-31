"""Fixtures for the agent loop and LLM client tests: a scripted model and a stage context stub."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import cast

from pydantic import BaseModel

from aegis_sdlc.ai.gateway import LLMCompletion, LLMMessage
from aegis_sdlc.ai.runtime import AgentLimits, AgentRuntime, MemoryStepSink
from aegis_sdlc.ai.tools import ToolResult, ToolSpec
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.integrations.aegis.errors import LLMError
from aegis_sdlc.pipeline.base import StageContext


class Echo(BaseModel):
    text: str = ""


class Done(BaseModel):
    summary: str


@dataclass
class ScriptedLLM:
    """Returns the scripted replies in order; an `LLMError` item is raised."""

    script: list[JsonValue | LLMError]
    calls: list[tuple[str, list[LLMMessage], str | None, float]] = field(default_factory=list)
    # the reply schema of each call, in order (the loop narrows it to `finish` for a forced last turn)
    schemas: list[Mapping[str, JsonValue]] = field(default_factory=list)
    tokens: tuple[int, int] | None = None

    async def complete(
        self,
        agent: str,
        messages: Sequence[LLMMessage],
        schema: Mapping[str, JsonValue],
        *,
        incident_id: str | None,
        timeout_s: float,
    ) -> LLMCompletion:
        self.calls.append((agent, list(messages), incident_id, timeout_s))
        self.schemas.append(schema)
        item = self.script.pop(0)
        if isinstance(item, LLMError):
            raise item
        tin, tout = self.tokens or (None, None)
        return LLMCompletion(value=item, model="m1", input_tokens=tin, output_tokens=tout)


def act(tool: str, **args: JsonValue) -> JsonValue:
    return {"thought": "t", "tool": tool, "args": dict(args)}


def echo_tool(refuse: bool = False) -> ToolSpec:
    async def handler(args: Echo) -> ToolResult:
        return ToolResult(f"echo {args.text}", refused=refuse)

    return ToolSpec("echo", "echoes", Echo, handler)


def context() -> StageContext:
    stub = SimpleNamespace(round=1, work_item=SimpleNamespace(incident_id="INC-1"))
    return cast(StageContext, stub)


def runtime(llm: ScriptedLLM, **limits: float) -> tuple[AgentRuntime, MemoryStepSink]:
    sink = MemoryStepSink()
    return AgentRuntime(llm=llm, sink=sink, limits=AgentLimits(**limits)), sink  # type: ignore[arg-type]
