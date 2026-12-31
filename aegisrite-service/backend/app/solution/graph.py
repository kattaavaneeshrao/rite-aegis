"""The solution graph: one LangGraph graph with a branch (decision G21).

    gather -> route -> straight:    draft -> end
                    -> investigate: investigate <-> tool ... -> explain -> end
                    -> chat:        investigate <-> tool ... -> respond -> end   (story 27a)

- **gather**: the solution's context, by code (app/solution/context.py). Skipped when the run
  already has it, as on the retry after a failed validation.
- **route**: a known fault with knowledge to cite takes the straight path. An unknown anomaly,
  or a fault with nothing relevant in kb, takes the investigation path (story 23).
- **draft**: the known fault's solution, one structured call (`solution.draft`).
- **investigate / tool**: the loop. Each step the model picks one read-only tool (the log
  window, the component's baseline, similar incidents by text, a knowledge search, recent
  incidents on the table) or says it is done. At most SOLUTION_MAX_TOOL_STEPS steps, and it
  stops early to leave time for the explanation. The retry after a failed validation doesn't
  investigate again.
- **explain**: the unknown anomaly's explanation (`solution.explain`): a timeline, likely causes
  tied to their lines, the checks to run next, and an action only if one clearly fits.

- **respond** (story 27a, G36): a chat turn enters the same graph at the loop, with the
  conversation; it ends in one structured call (`solution.chat`) that says something back and,
  when it has enough, gives a whole new version of the solution. Validation is outside.

Three conditions hold (G21): the graph runs inside a Core activity, which keeps durability and
retries, so LangGraph's checkpointer isn't used; every model call goes through the LLM gateway
(redaction, quoted data, schema with one repair, breaker); and validation (G26) runs outside
the graph, on what it returns.
"""

import time
from collections.abc import Awaitable, Callable
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from app.ai.gateway import Completion, LLMGateway, Message
from app.solution.context import SolutionContext
from app.solution.draft import (
    CHAT_TASK,
    EXPLAIN_TASK,
    INVESTIGATE_TASK,
    STEP_SCHEMA,
    TASK,
    build_chat_messages,
    build_explain_messages,
    build_messages,
    build_step_messages,
    chat_schema,
    draft_schema,
    explain_schema,
)
from app.solution.tools import DONE, InvestigationTools

STRAIGHT = "straight"
INVESTIGATE = "investigate"
# Below this many seconds left, no call is attempted: the catalog answers instead (G27).
MIN_DRAFT_SECONDS = 1.0


class SolutionState(TypedDict, total=False):
    context: SolutionContext | None
    deadline: float  # time.monotonic() by which the last answer must be back
    feedback: str | None  # the validation error the retry corrects
    path: str
    draft: dict[str, Any] | None
    unavailable: str | None
    model: str | None
    flagged: list[str]
    gathered_ms: int
    drafted_ms: int
    # The investigation loop (story 23).
    calls: list[dict[str, Any]]  # each step: tool, arguments, reason, result, latency_ms
    next: dict[str, Any] | None
    investigated: bool
    # A chat turn (story 27a): the conversation so far, and the solution shown now.
    chat: list[dict[str, str]] | None
    current: dict[str, Any] | None


def build_graph(
    llm: LLMGateway,
    gather: Callable[[], Awaitable[SolutionContext | None]],
    *,
    tools: InvestigationTools | None = None,
    max_steps: int = 0,
) -> Any:
    # Time kept back for the explanation or reply: one whole answer's call (E2E-07).
    reserve = llm.config.answer_timeout_seconds

    async def ask(
        task: str, messages: list[Message], schema: dict[str, Any], deadline: float
    ) -> dict[str, Any]:
        remaining = deadline - time.monotonic()
        if remaining < MIN_DRAFT_SECONDS:
            return {"draft": None, "unavailable": "slow"}
        started = time.monotonic()
        result = await llm.complete_structured(
            task, messages, schema, timeout=remaining, answer=True
        )
        took = int((time.monotonic() - started) * 1000)
        if isinstance(result, Completion):
            return {
                "draft": result.value,
                "unavailable": None,
                "model": result.model,
                "flagged": list(result.flagged),
                "drafted_ms": took,
            }
        return {"draft": None, "unavailable": result.reason, "drafted_ms": took}

    async def gather_node(state: SolutionState) -> dict[str, Any]:
        if state.get("context") is not None:
            return {}
        started = time.monotonic()
        context = await gather()
        return {"context": context, "gathered_ms": int((time.monotonic() - started) * 1000)}

    def route_node(state: SolutionState) -> dict[str, Any]:
        if state.get("path"):
            return {}  # the retry keeps the first run's path
        context = state["context"]
        if context is None:
            raise RuntimeError("the solution graph has no context yet")
        relevant = context.known_fault and bool(context.knowledge.passages)
        return {"path": STRAIGHT if relevant else INVESTIGATE}

    def after_route(state: SolutionState) -> str:
        if state.get("chat"):
            # A chat turn always enters at the loop (G21), whatever the incident's path.
            return "respond" if state.get("investigated") else "investigate"
        if state["path"] == STRAIGHT:
            return "draft"
        return "explain" if state.get("investigated") else "investigate"

    async def investigate_node(state: SolutionState) -> dict[str, Any]:
        context = state["context"]
        if context is None:
            raise RuntimeError("the solution graph has no context yet")
        calls = list(state.get("calls") or [])
        left = max_steps - len(calls)
        if tools is None or left <= 0 or state["deadline"] - time.monotonic() < reserve:
            return {"next": None, "investigated": True}
        remaining = state["deadline"] - time.monotonic() - reserve
        result = await llm.complete_structured(
            INVESTIGATE_TASK,
            build_step_messages(context, calls, left, state.get("chat")),
            STEP_SCHEMA,
            remaining,
        )
        if not isinstance(result, Completion) or result.value["tool"] == DONE:
            return {"next": None, "investigated": True}
        step = result.value
        repeated = any(
            c["tool"] == step["tool"] and c["arguments"] == step["arguments"] for c in calls
        )
        if repeated:
            return {"next": None, "investigated": True}
        return {"next": step}

    async def tool_node(state: SolutionState) -> dict[str, Any]:
        context, step = state["context"], state["next"]
        if context is None or step is None or tools is None:
            raise RuntimeError("the tool node needs a context, a step and tools")
        started = time.monotonic()
        result = await tools.run(step["tool"], step["arguments"], context)
        call = {
            **step,
            "result": result,
            "latency_ms": int((time.monotonic() - started) * 1000),
        }
        return {"calls": [*(state.get("calls") or []), call], "next": None}

    def after_investigate(state: SolutionState) -> str:
        if state.get("next"):
            return "tool"
        return "respond" if state.get("chat") else "explain"

    async def draft_node(state: SolutionState) -> dict[str, Any]:
        context = state["context"]
        if context is None:
            raise RuntimeError("the solution graph has no context yet")
        messages = build_messages(context, state.get("feedback"))
        return await ask(TASK, messages, draft_schema(context), state["deadline"])

    async def explain_node(state: SolutionState) -> dict[str, Any]:
        context = state["context"]
        if context is None:
            raise RuntimeError("the solution graph has no context yet")
        messages = build_explain_messages(
            context, list(state.get("calls") or []), state.get("feedback")
        )
        return await ask(EXPLAIN_TASK, messages, explain_schema(context), state["deadline"])

    async def respond_node(state: SolutionState) -> dict[str, Any]:
        context = state["context"]
        if context is None:
            raise RuntimeError("the solution graph has no context yet")
        messages = build_chat_messages(
            context,
            list(state.get("chat") or []),
            list(state.get("calls") or []),
            state.get("current"),
            state.get("feedback"),
        )
        return await ask(CHAT_TASK, messages, chat_schema(context), state["deadline"])

    def after_gather(state: SolutionState) -> str:
        return "route" if state.get("context") is not None else END

    graph = StateGraph(SolutionState)
    graph.add_node("gather", gather_node)
    graph.add_node("route", route_node)
    graph.add_node("draft", draft_node)
    graph.add_node("investigate", investigate_node)
    graph.add_node("tool", tool_node)
    graph.add_node("explain", explain_node)
    graph.add_node("respond", respond_node)
    graph.add_edge(START, "gather")
    graph.add_conditional_edges("gather", after_gather, {"route": "route", END: END})
    graph.add_conditional_edges(
        "route",
        after_route,
        {
            "draft": "draft",
            "investigate": "investigate",
            "explain": "explain",
            "respond": "respond",
        },
    )
    graph.add_conditional_edges(
        "investigate",
        after_investigate,
        {"tool": "tool", "explain": "explain", "respond": "respond"},
    )
    graph.add_edge("tool", "investigate")
    graph.add_edge("draft", END)
    graph.add_edge("explain", END)
    graph.add_edge("respond", END)
    return graph.compile()
