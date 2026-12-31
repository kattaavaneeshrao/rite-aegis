"""One Ask Aegis turn (story C-09, plan C9): the Assistant agent's model picks read-only tools or
answers, at most ASK_MAX_TOOL_STEPS steps, within ASK_TURN_SECONDS. Each step is an event the
API streams as one line of NDJSON:

    {"type": "status", "text": "Looking into it"}
    {"type": "tool", "tool": "open_incidents", "arguments": {}}
    {"type": "result", "tool": "open_incidents", "summary": "- INC-... F01 HIGH ..."}
    {"type": "delta", "text": "Two incidents "}      (the answer, as the model writes it)
    {"type": "answer", "text": "...", "tools": ["open_incidents"]}
    {"type": "error", "text": "The model is unavailable (timeout)"}

The turn ends with exactly one `answer` or `error`. The answer is streamed as it is written, in
`delta` events, then whole, masked, in the `answer` (a model whose provider can't stream gives it
whole at once). The map setup's answers come whole, with their checked proposals.

In map setup (story C-11) the tools read the environment's map instead, and an answer may carry
proposed changes to the map's draft, checked against the map before they are shown:

    {"type": "answer", "text": "...", "tools": [...], "proposals": [...], "notes": [...]}

Time (Aegis v2 refinement). A slow model used to end a question that needed several lookups with
"no answer within 54 s": each lookup was its own model call, and the answer got what was left.
Now:

- a step may name several independent lookups (`action` and `also`), which run at the same time,
  and `more: false` says they are all it needs, so the answer is written next without another
  step;
- the answer's time is kept back (WRITE_RESERVE_SECONDS): lookups stop when it is needed;
- a lookup that fails or takes too long (TOOL_SECONDS) says so to the model, not to the person;
- while a model call runs, a `status` says what is happening and how long it has taken;
- a turn that runs out of time still ends with an `answer`, marked `"partial": true`, made from
  what the lookups found, never with an empty error, once there is anything to say.

The turn is a LangGraph graph (the same shape as the Diagnose agent's, app/solution/graph.py):

    decide <-> tools ... -> write -> end

- **decide**: the investigation step. The model picks lookups (read-only tools) or answers; a
  step that has what it needs, or is out of time or steps, goes to write.
- **tools**: the step's lookups, run together; their answers go back to decide.
- **write**: the answer, streamed, whole, or made from what was found.

The graph runs inside the API request (not a Temporal activity: a turn is a person's live
conversation, streamed, not durable work), so LangGraph's checkpointer isn't used; every model
call goes through the LLM gateway. Nodes put their events on a queue that `run_turn` streams.
"""

import asyncio
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from app.ai.gateway import Completion, LLMGateway, Message
from app.ask.proposals import Checked
from app.ask.steps import (
    ANSWER,
    MIN_STEP_SECONDS,
    OPERATE,
    WRITE_RESERVE_SECONDS,
    AskMode,
    Tools,
    beat,
    calls_of,
    look,
    model_trouble,
    short_summary,
    write_answer,
)
from app.prompts import render

DECIDE = "decide"
TOOLS_NODE = "tools"
WRITE = "write"
_DONE = object()  # ends the event queue


class AskState(TypedDict, total=False):
    step: int  # decisions made so far
    looked: list[Message]  # what the lookups answered, as data for the next decision
    found: list[tuple[str, dict[str, Any], str]]
    used: list[str]
    enough: bool  # the last step said (`more: false`) its lookups are all that is needed
    messages: list[Message]  # the last decision's messages: the answer is written from them
    pending: list[tuple[str, dict[str, Any]]]  # the lookups the last decision asked for
    route: str  # where decide sends the turn next
    draft: str  # the step's own words, for write to fall back to
    note: str  # why the model could not decide, for write's partial answer


def build_graph(
    llm: LLMGateway,
    tools: Tools,
    emit: Callable[[dict[str, Any]], None],
    *,
    product: str,
    environment: str,
    question: str,
    history: list[tuple[str, str]],
    max_steps: int,
    deadline: float,
    started: float,
    mode: AskMode,
    check: Callable[[Any], Awaitable[Checked]] | None,
    asker: str,
) -> Any:
    tool_list = "\n".join(f"- {name}: {about}" for name, about in mode.tools.items())
    earlier = "\n".join(f"{role}: {text}" for role, text in history[-10:])

    async def decide_node(state: AskState) -> dict[str, Any]:
        step = state.get("step", 0)
        looked = list(state.get("looked") or [])
        found = list(state.get("found") or [])
        used = list(state.get("used") or [])
        steps_left = max_steps - step
        messages = [
            Message.system(
                render(
                    mode.prompt,
                    product=product,
                    environment=environment,
                    tools=tool_list if steps_left else "(none left: answer now)",
                    steps_left=steps_left,
                    asker=asker or "Someone signed in to the console.",
                )
            ),
            *([Message.data("the conversation so far", earlier)] if earlier else []),
            Message.user(question),
            *looked,
        ]

        def write(draft: str = "", note: str = "") -> dict[str, Any]:
            emit({"type": "status", "text": "Writing the answer"})
            return {"route": WRITE, "messages": messages, "draft": draft, "note": note}

        # With lookups made, a step is only worth its time while the answer still has its own.
        budget = deadline - time.monotonic() - (WRITE_RESERVE_SECONDS if found else 0.0)
        if found and (state.get("enough") or budget < MIN_STEP_SECONDS):
            return write()
        emit({"type": "status", "text": "Looking into it" if step == 0 else "Thinking it over"})
        call = asyncio.create_task(
            llm.complete_structured(
                mode.task, messages, mode.schema, timeout=max(budget, 0.0), answer=True
            )
        )
        async for beat_event in beat(call, "Still thinking it over", started):
            emit(beat_event)
        result = call.result()
        if not isinstance(result, Completion):
            if found:  # the lookups were made: say what they found
                return write(note=model_trouble(result))
            emit(
                {
                    "type": "error",
                    "text": f"The model couldn't answer: {model_trouble(result)}. Nothing was "
                    "lost: ask again, or ask about one thing at a time.",
                }
            )
            return {"route": END}
        choice = result.value
        if choice["action"] == ANSWER and not mode.proposes:
            return write(draft=str(choice.get("answer") or "").strip())
        if choice["action"] == ANSWER:
            text = str(choice.get("answer") or "").strip()
            if not text:
                emit({"type": "error", "text": "The model gave an empty answer"})
                return {"route": END}
            checked = await check(choice.get("proposals")) if check else Checked()
            emit(
                {"type": "answer", "text": text, "tools": used}
                | {"proposals": checked.proposals, "notes": checked.notes}
            )
            return {"route": END}
        if not steps_left:
            if found:  # out of steps with lookups made: write from them rather than fail
                return write()
            emit({"type": "error", "text": "No answer within the steps allowed"})
            return {"route": END}
        calls = calls_of(choice, mode.tools)
        if not calls:
            # It named something that is not a tool: tell it, and let it choose again.
            looked.append(
                Message.data("the lookup you asked for", f"There is no tool {choice['action']!r}.")
            )
            return {"route": DECIDE, "step": step + 1, "looked": looked}
        return {
            "route": TOOLS_NODE,
            "step": step + 1,
            "pending": calls,
            "enough": choice.get("more") is False,
            "messages": messages,
        }

    async def tools_node(state: AskState) -> dict[str, Any]:
        calls = state["pending"]
        looked = list(state.get("looked") or [])
        found = list(state.get("found") or [])
        used = list(state.get("used") or [])
        for name, arguments in calls:
            emit({"type": "tool", "tool": name, "arguments": arguments})
        if len(calls) > 1:
            emit({"type": "status", "text": f"Looking up {len(calls)} things together"})
        running = [
            asyncio.create_task(
                look(tools, name, arguments, product, environment, deadline - time.monotonic())
            )
            for name, arguments in calls
        ]
        try:
            for (name, arguments), task in zip(calls, running, strict=True):
                async for beat_event in beat(task, f"Still reading {name}", started):
                    emit(beat_event)
                text = task.result()
                used.append(name)
                found.append((name, arguments, text))
                emit({"type": "result", "tool": name, "summary": short_summary(text)})
                looked.append(
                    Message.data(f"{name}({json.dumps(arguments, sort_keys=True)}) answered", text)
                )
        finally:
            for task in running:
                if not task.done():
                    task.cancel()
        return {"looked": looked, "found": found, "used": used, "pending": []}

    async def write_node(state: AskState) -> dict[str, Any]:
        async for event in write_answer(
            llm,
            state["messages"],
            deadline,
            state.get("draft", ""),
            list(state.get("found") or []),
            list(state.get("used") or []),
            state.get("note", ""),
        ):
            emit(event)
        return {}

    def after_decide(state: AskState) -> str:
        return state["route"]

    graph = StateGraph(AskState)
    graph.add_node(DECIDE, decide_node)
    graph.add_node(TOOLS_NODE, tools_node)
    graph.add_node(WRITE, write_node)
    graph.add_edge(START, DECIDE)
    graph.add_conditional_edges(
        DECIDE, after_decide, {DECIDE: DECIDE, TOOLS_NODE: TOOLS_NODE, WRITE: WRITE, END: END}
    )
    graph.add_edge(TOOLS_NODE, DECIDE)
    graph.add_edge(WRITE, END)
    return graph.compile()


async def run_turn(
    llm: LLMGateway,
    tools: Tools,
    *,
    product: str,
    environment: str,
    question: str,
    history: list[tuple[str, str]],
    max_steps: int,
    seconds: float,
    mode: AskMode = OPERATE,
    check: Callable[[Any], Awaitable[Checked]] | None = None,
    asker: str = "",
) -> AsyncIterator[dict[str, Any]]:
    """`check` makes the model's proposals concrete against the map (map setup only); `asker`
    says who is asking and what their roles let them do (app.ask.assistant.asker)."""
    started = time.monotonic()
    queue: asyncio.Queue[Any] = asyncio.Queue()
    graph = build_graph(
        llm,
        tools,
        queue.put_nowait,
        product=product,
        environment=environment,
        question=question,
        history=history,
        max_steps=max_steps,
        deadline=started + seconds,
        started=started,
        mode=mode,
        check=check,
        asker=asker,
    )

    async def run() -> None:
        try:
            await graph.ainvoke({}, {"recursion_limit": 2 * max_steps + 12})
        finally:
            queue.put_nowait(_DONE)

    runner = asyncio.create_task(run())
    try:
        while (event := await queue.get()) is not _DONE:
            yield event
        await runner  # a failure in a node is raised here, as it was in the loop before
    finally:
        if not runner.done():
            runner.cancel()
