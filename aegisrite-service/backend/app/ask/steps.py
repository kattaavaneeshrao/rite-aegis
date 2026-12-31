"""What an Ask Aegis turn is made of, apart from the graph that runs it (app/ask/graph.py): the
model tasks and schemas, the two modes (operate, map setup), and the steps' helpers: the lookups
(run together, each within its own time), the heartbeat `status` events, and the answer's writing
(streamed, whole, or made from what was found). The event shapes and the time rules are in
app/ask/graph.py's docstring.
"""

import asyncio
import json
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any, Protocol

from app.ai.gateway import Completion, LLMGateway, Message, StreamUnavailable, Unavailable
from app.ai.providers import ProviderRequest
from app.ask.map_tools import MAP_TOOLS
from app.ask.proposals import MAX_CHANGES, MAX_PROPOSALS
from app.ask.tools import TOOLS
from app.prompts import render

ASK_TASK = "ask.step"
ANSWER_TASK = "ask.answer"
ANSWER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["answer"],
    "properties": {"answer": {"type": "string", "maxLength": 3000}},
}
MAP_SETUP_TASK = "ask.map_setup"
ANSWER = "answer"
SUMMARY_CHARS = 200
# Time kept back for writing the answer once the lookups are done: a model that writes about
# 20 words a second needs about this long for a short answer.
WRITE_RESERVE_SECONDS = 25.0
# Below this, a step is not attempted: the answer is written (or made) from what there is.
MIN_STEP_SECONDS = 4.0
# One lookup: the knowledge base alone may wait a few seconds before the catalog answers.
TOOL_SECONDS = 15.0
# Lookups one step may start (the first, and up to three in `also`).
MAX_PARALLEL = 4
# How often a status says a model call is still running.
PROGRESS_SECONDS = 8.0
# What of each lookup's answer a partial answer carries.
PARTIAL_RESULT_CHARS = 700


def _schema(tools: dict[str, str], *, proposes: bool) -> dict[str, Any]:
    properties: dict[str, Any] = {
        "action": {"type": "string", "enum": [*tools, ANSWER]},
        "arguments": {"type": "object"},
        "answer": {"type": "string", "maxLength": 3000},
        # More lookups that do not depend on each other or on `action`'s answer: run together.
        "also": {
            "type": "array",
            "maxItems": MAX_PARALLEL - 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["action", "arguments"],
                "properties": {
                    "action": {"type": "string", "enum": [*tools]},
                    "arguments": {"type": "object"},
                },
            },
        },
        # False: these lookups are all that is needed, so the answer is written next, without
        # another decision. True (or absent): decide again once they have answered.
        "more": {"type": "boolean"},
    }
    required = ["action", "arguments", "answer"]
    if proposes:
        properties["proposals"] = {
            "type": "array",
            "maxItems": MAX_PROPOSALS,
            "items": {
                "type": "object",
                "required": ["label", "changes"],
                "properties": {
                    "label": {"type": "string", "maxLength": 80},
                    "changes": {
                        "type": "array",
                        "maxItems": MAX_CHANGES,
                        "items": {"type": "object"},
                    },
                },
            },
        }
        required.append("proposals")
    return {
        "type": "object",
        "additionalProperties": False,
        "required": required,
        "properties": properties,
    }


class Tools(Protocol):
    async def run(
        self, name: str, arguments: dict[str, Any], product: str, environment: str
    ) -> str: ...


@dataclass(frozen=True)
class AskMode:
    """What a conversation's turns use: the model task, the prompt, the tools, and whether an
    answer may propose draft changes."""

    task: str
    prompt: str
    tools: dict[str, str]
    proposes: bool

    @property
    def schema(self) -> dict[str, Any]:
        return _schema(self.tools, proposes=self.proposes)


OPERATE = AskMode(ASK_TASK, "assistant/ask/step", TOOLS, proposes=False)
MAP_SETUP = AskMode(MAP_SETUP_TASK, "assistant/ask/map_setup", MAP_TOOLS, proposes=True)
STEP_SCHEMA = OPERATE.schema


def _stub_step(request: ProviderRequest) -> dict[str, Any]:
    return {
        "action": ANSWER,
        "arguments": {},
        "answer": "Stand-in model (stub): no real answer. Link a model to the Assistant agent.",
    }


def _stub_map_step(request: ProviderRequest) -> dict[str, Any]:
    return {**_stub_step(request), "proposals": []}


STUB_RESPONDERS: dict[str, Callable[[ProviderRequest], Any]] = {
    ASK_TASK: _stub_step,
    MAP_SETUP_TASK: _stub_map_step,
}


def short_summary(text: str) -> str:
    first = text.strip().splitlines()[0] if text.strip() else ""
    more = len(text.strip().splitlines()) - 1
    return (first[:SUMMARY_CHARS] + (f" (+{more} more)" if more > 0 else "")).strip()


def model_trouble(unavailable: Unavailable) -> str:
    """What went wrong with the model, in words for a person."""
    if unavailable.reason in ("timeout", "no_time"):
        return f"the model was too slow ({unavailable.detail or unavailable.reason})"
    return f"{unavailable.detail or unavailable.reason} ({unavailable.reason})"


def partial_answer(found: list[tuple[str, dict[str, Any], str]], why: str, draft: str = "") -> str:
    """An answer made from what the lookups found, for when the model could not write one in time:
    the step's own line on what it would say, if it gave one, then a notice, then each lookup's
    answer as it came back (shortened)."""
    parts = [draft] if draft else []
    parts.append(
        f"I couldn't write the whole answer in time ({why}), so this is what I found, as it came "
        "back. Ask again, or ask about one thing at a time, for a written answer."
    )
    for name, arguments, text in found:
        shown = text.strip()
        if len(shown) > PARTIAL_RESULT_CHARS:
            shown = shown[:PARTIAL_RESULT_CHARS].rstrip() + " ..."
        used = f"{name}({json.dumps(arguments, sort_keys=True)})" if arguments else name
        parts.append(f"**{used}**\n{shown}")
    return "\n\n".join(parts)


async def beat(task: asyncio.Task[Any], what: str, started: float) -> AsyncIterator[dict[str, Any]]:
    """`status` events, every PROGRESS_SECONDS, until `task` is done: so a slow model is seen
    working, with how long it has been. The caller reads the task's result afterwards."""
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=PROGRESS_SECONDS)
            if done:
                return
            yield {"type": "status", "text": f"{what} ({int(time.monotonic() - started)} s)"}
    finally:
        if not task.done():
            task.cancel()


async def write_answer(
    llm: LLMGateway,
    messages: list[Message],
    deadline: float,
    draft: str,
    found: list[tuple[str, dict[str, Any], str]],
    used: list[str],
    note: str = "",
) -> AsyncIterator[dict[str, Any]]:
    """The answer, streamed as the model writes it; whole at once when its provider can't
    stream; and when the model can't finish in time, an answer made from what was found (marked
    `partial`), or the step's own words, never an empty error once there is anything to say."""
    asked = [*messages, Message.user(render("assistant/ask/write_answer"))]
    written = ""
    why = note
    try:
        async for piece in llm.stream_text(
            ANSWER_TASK, asked, timeout=max(deadline - time.monotonic(), 0.0)
        ):
            written += piece
            yield {"type": "delta", "text": piece}
    except StreamUnavailable as exc:
        why = model_trouble(exc.unavailable)
        if written:
            written += "\n\n(The answer was cut short.)"
            yield {"type": "answer", "text": written.strip(), "tools": used, "partial": True}
            return
        if exc.unavailable.reason == "no_stream":
            whole = await llm.complete_structured(
                ANSWER_TASK,
                asked,
                ANSWER_SCHEMA,
                timeout=max(deadline - time.monotonic(), 0.0),
                answer=True,
            )
            if isinstance(whole, Completion):
                written = str(whole.value["answer"])
            else:
                why = model_trouble(whole)
    text = written.strip()
    if text:
        yield {"type": "answer", "text": text, "tools": used}
        return
    if found:
        yield {
            "type": "answer",
            "text": partial_answer(found, why or "no answer came", draft),
            "tools": used,
            "partial": True,
        }
        return
    if draft:
        yield {"type": "answer", "text": draft, "tools": used, "partial": True}
        return
    if why:
        yield {
            "type": "error",
            "text": f"The model couldn't answer: {why}. Nothing was lost: ask again, or ask "
            "about one thing at a time.",
        }
        return
    yield {"type": "error", "text": "The model gave an empty answer"}


async def look(
    tools: Tools,
    name: str,
    arguments: dict[str, Any],
    product: str,
    environment: str,
    limit: float,
) -> str:
    """One lookup, within TOOL_SECONDS and the turn's own time (`limit`); a failure is the
    lookup's answer, so the model can say so and still use the rest."""
    seconds = min(TOOL_SECONDS, max(limit, 1.0))
    try:
        return await asyncio.wait_for(
            tools.run(name, arguments, product, environment), timeout=seconds
        )
    except TimeoutError:
        return f"{name} took longer than {seconds:g} s and was stopped; it has no answer."
    except Exception as exc:
        return f"{name} failed ({type(exc).__name__}); it has no answer."


def calls_of(choice: dict[str, Any], names: dict[str, str]) -> list[tuple[str, dict[str, Any]]]:
    """The lookups a step asks for: its `action`, then `also`, without repeats and only tools
    that exist, at most MAX_PARALLEL."""
    asked = [(str(choice["action"]), dict(choice.get("arguments") or {}))]
    asked += [
        (str(extra.get("action")), dict(extra.get("arguments") or {}))
        for extra in choice.get("also") or []
        if isinstance(extra, dict)
    ]
    calls: list[tuple[str, dict[str, Any]]] = []
    for name, arguments in asked:
        if name in names and (name, arguments) not in calls:
            calls.append((name, arguments))
    return calls[:MAX_PARALLEL]
