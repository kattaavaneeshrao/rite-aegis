"""The agent turn loop as a small LangGraph graph: each agent's local state, saved after every turn.

The turn is the one `ai.loop.run_stage` takes (messages, one model call, one action, one observation, the budgets and
the finish-only last turn); here every turn is a graph step whose state (`AgentLoopState`) is checkpointed. Each agent
run has a thread of its own, `<work item>:<stage run>:<stage>:<n>`, in the work item's checkpoint store: the state is
private to that agent (the Reviewer never sees the Coder's), and an agent whose worker died continues at its last turn
instead of starting over.

The work item's graph makes the checkpointer available to the loop (`bind_checkpointer`). Without one (a stage run
outside the graph, a unit test) the loop runs as `run_stage` does, in memory.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, TypedDict

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.ai.gateway import LLMClient
from aegis_sdlc.ai.loop import (
    FinishCheck,
    LoopProgress,
    StageResult,
    StopStatus,
    TurnEnd,
    loop_setup,
    record_end,
    record_start,
    run_stage,
    stage_result,
    take_turn,
)
from aegis_sdlc.ai.runtime import AgentLimits, AgentRuntime, build_runtime
from aegis_sdlc.ai.scaffold import StagePrompts
from aegis_sdlc.ai.tools import ToolSpec
from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import Stage
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.pipeline.base import StageContext

logger = logging.getLogger(__name__)

# the work item graph's checkpointer while it runs; agent loops started inside it keep their state there
_SAVER: ContextVar[BaseCheckpointSaver[Any] | None] = ContextVar("aegis_sdlc_loop_saver", default=None)
# how many loops each stage run started in this task: a stage that runs its loop twice gets two threads
_CALLS: ContextVar[dict[str, int] | None] = ContextVar("aegis_sdlc_loop_calls", default=None)


@contextmanager
def bind_checkpointer(saver: BaseCheckpointSaver[Any]) -> Iterator[None]:
    """Let agent loops started in this block keep their state in `saver`."""
    saver_token = _SAVER.set(saver)
    calls_token = _CALLS.set({})
    try:
        yield
    finally:
        _SAVER.reset(saver_token)
        _CALLS.reset(calls_token)


class AgentLoopState(TypedDict, total=False):
    """One agent run's local state: its steps and counters, and how it ended."""

    loop: dict[str, JsonValue]
    status: str | None
    reason: str | None
    finish: dict[str, JsonValue] | None


@dataclass(frozen=True)
class GraphLoop:
    """The production `StageLoop`: `run_stage`'s turns, each one a checkpointed step of the agent's own graph.

    Every run is a fresh conversation on the agent key of its stage (no context is carried from another stage).
    """

    settings: Settings
    llm: LLMClient
    factory: async_sessionmaker[AsyncSession]

    async def run[F: BaseModel](
        self,
        stage: Stage,
        ctx: StageContext,
        tools: Sequence[ToolSpec],
        prompts: StagePrompts,
        schema: type[F],
        *,
        limits: AgentLimits | None = None,
        finish_check: FinishCheck[F] | None = None,
    ) -> StageResult[F]:
        """Run the stage to `finish` or a stop, continuing a run its worker did not finish."""
        runtime = build_runtime(
            self.settings,
            self.llm,
            self.factory,
            work_item_id=ctx.work_item.id,
            stage=stage.value,
            round=ctx.round,
            limits=limits,
        )
        saver = _SAVER.get()
        calls = _CALLS.get()
        if saver is None or calls is None:
            return await run_stage(stage, ctx, tools, prompts, schema, runtime, finish_check=finish_check)
        key = f"{ctx.stage_run_id}:{stage.value}"
        calls[key] = calls.get(key, 0) + 1
        thread = f"{ctx.work_item.id}:{key}:{calls[key]}"
        return await run_checkpointed(
            stage, ctx, tools, prompts, schema, runtime, saver=saver, thread=thread, finish_check=finish_check
        )


async def run_checkpointed[F: BaseModel](
    stage: Stage,
    ctx: StageContext,
    tools: Sequence[ToolSpec],
    prompts: StagePrompts,
    schema: type[F],
    runtime: AgentRuntime,
    *,
    saver: BaseCheckpointSaver[Any],
    thread: str,
    finish_check: FinishCheck[F] | None = None,
) -> StageResult[F]:
    """`run_stage` with every turn (`take_turn`) a checkpointed graph step on `thread` (continued if unfinished)."""
    setup = loop_setup(stage, ctx, tools, prompts, schema, runtime, finish_check)

    async def start(state: AgentLoopState) -> dict[str, Any]:
        progress = LoopProgress.fresh()
        await record_start(setup, progress)
        return {"loop": progress.dump(), "status": None}

    async def turn(state: AgentLoopState) -> dict[str, Any]:
        progress = LoopProgress.load(state.get("loop") or {})
        end = await take_turn(setup, progress)
        if end is None:
            return {"loop": progress.dump()}
        finish: dict[str, JsonValue] | None = (
            end.finish.model_dump(mode="json") if end.finish is not None else None
        )
        return {"loop": progress.dump(), "status": end.status, "reason": end.reason, "finish": finish}

    async def end(state: AgentLoopState) -> dict[str, Any]:
        await record_end(setup, LoopProgress.load(state.get("loop") or {}), _turn_end(schema, state))
        return {}

    def after_turn(state: AgentLoopState) -> str:
        return "end" if state.get("status") else "turn"

    builder: StateGraph[AgentLoopState, Any, AgentLoopState, AgentLoopState] = StateGraph(AgentLoopState)
    builder.add_node("start", start)
    builder.add_node("turn", turn)
    builder.add_node("end", end)
    builder.add_edge(START, "start")
    builder.add_edge("start", "turn")
    builder.add_conditional_edges("turn", after_turn, ["turn", "end"])
    builder.add_edge("end", END)
    graph = builder.compile(checkpointer=saver)
    # every turn is a step: room for the step budget, the forced last turn and rate-limit waits
    config: Any = {
        "configurable": {"thread_id": thread},
        "recursion_limit": 2 * runtime.limits.max_steps + 20,
    }
    snapshot = await graph.aget_state(config)
    values: dict[str, Any] = dict(snapshot.values or {})
    where = {"thread": thread, "stage": str(stage)}
    if values.get("status") and not snapshot.next:
        logger.info("agent loop already ended in its checkpoint", extra={"context": where})
        final: dict[str, Any] = values
    else:
        if snapshot.next:
            done = LoopProgress.load(values.get("loop") or {}).state.n
            logger.info(
                "agent loop continues from its checkpoint", extra={"context": {**where, "steps_done": done}}
            )
        start_input: Any = None if snapshot.next else {}
        final = await graph.ainvoke(start_input, config, durability="sync")
    logger.info(
        "agent loop ended",
        extra={
            "context": {**where, "status": final.get("status"), "reason": (final.get("reason") or "")[:200]}
        },
    )
    return stage_result(setup, LoopProgress.load(final.get("loop") or {}), _turn_end(schema, final))


def _turn_end[F: BaseModel](schema: type[F], state: Mapping[str, Any]) -> TurnEnd[F]:
    """How the run ended, as its checkpointed state says."""
    status: StopStatus = state.get("status") or "llm_error"
    finish = state.get("finish")
    return TurnEnd(
        status=status,
        reason=state.get("reason") or "",
        finish=schema.model_validate(finish) if status == "finished" and finish is not None else None,
    )


def graph_loop(settings: Settings, llm: LLMClient, factory: async_sessionmaker[AsyncSession]) -> GraphLoop:
    """The loop the registry hands to every model agent."""
    return GraphLoop(settings, llm, factory)
