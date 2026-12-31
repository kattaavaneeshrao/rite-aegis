"""What the loop runs on: budgets, the step sink and the bundle `run_stage` takes."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field, replace
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.ai.gateway import LLMClient
from aegis_sdlc.ai.step_events import step_event_data
from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import EventType, StepKind
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.models.tables import WorkItem
from aegis_sdlc.services import outbox, step_log


@dataclass(frozen=True)
class AgentLimits:
    """Budgets of one `run_stage` call. Hitting one ends the run with a stop status, never an exception."""

    max_steps: int = 40
    max_seconds: float = 1200.0
    max_tokens: int = 400_000
    llm_timeout_s: float = 120.0
    tool_timeout_s: float = 120.0
    observation_chars: int = 6000
    history_chars: int = 40_000
    context_chars: int = 40_000
    recent_steps: int = 6
    window_lines: int = 100
    max_format_errors: int = 5
    max_refusals: int = 10
    max_repeats: int = 4

    @classmethod
    def from_settings(cls, settings: Settings) -> AgentLimits:
        """Limits from `SDLC_AGENT_*`; the wall clock is held under the stage timeout so the loop stops first."""
        ceiling = max(1.0, settings.stage_timeout_seconds * 0.9)
        return cls(
            max_steps=settings.agent_max_steps,
            max_seconds=min(float(settings.agent_max_seconds), ceiling),
            max_tokens=settings.agent_max_tokens,
            llm_timeout_s=settings.llm_timeout_seconds,
            tool_timeout_s=settings.agent_tool_timeout_seconds,
            observation_chars=settings.agent_observation_chars,
            history_chars=settings.agent_history_chars,
            context_chars=settings.agent_context_chars,
            recent_steps=settings.agent_recent_steps,
            window_lines=settings.agent_window_lines,
            max_format_errors=settings.agent_max_format_errors,
            max_refusals=settings.agent_max_refusals,
        )


def limits_for(
    settings: Settings,
    *,
    max_steps: int | None = None,
    max_seconds: float | None = None,
    max_tokens: int | None = None,
    context_chars: int | None = None,
) -> AgentLimits:
    """The settings' limits with a stage's own step, time, token and context budgets (still under the stage timeout)."""
    base = AgentLimits.from_settings(settings)
    return replace(
        base,
        max_steps=max_steps if max_steps is not None else base.max_steps,
        max_seconds=min(max_seconds, base.max_seconds) if max_seconds is not None else base.max_seconds,
        max_tokens=max_tokens if max_tokens is not None else base.max_tokens,
        context_chars=context_chars if context_chars is not None else base.context_chars,
    )


@dataclass(frozen=True)
class StepEntry:
    """One thing the loop did, already redacted, for the step log."""

    kind: StepKind
    decision: str
    rationale: str
    input: dict[str, JsonValue]
    output: dict[str, JsonValue]


class StepSink(Protocol):
    """Where every prompt, reply, tool call, refusal and observation is written."""

    async def record(self, entry: StepEntry) -> None:
        """Persist one entry."""
        ...


@dataclass
class MemoryStepSink:
    """Keeps entries in a list (tests, dry runs)."""

    entries: list[StepEntry] = field(default_factory=list)

    async def record(self, entry: StepEntry) -> None:
        """Append to `entries`."""
        self.entries.append(entry)


class DbStepSink:
    """Appends to the hash-chained step log, one short transaction per entry, and queues a `step` event.

    The event goes into the outbox in the same transaction (see `agents.step_events`); the delivery sweep sends
    it, in order with the item's other events.

    Args:
        factory: Session factory.
        work_item_id: The work item the steps belong to.
        stage: Stage name (`planner`, `qa`, ...).
        round: Rework round of this run.
        events: Queue a `step` event per loop step (default). Off for dry runs.
    """

    def __init__(
        self,
        factory: async_sessionmaker[AsyncSession],
        work_item_id: uuid.UUID,
        stage: str,
        round: int,
        *,
        events: bool = True,
    ) -> None:
        self._factory = factory
        self._work_item_id = work_item_id
        self._stage = stage
        self._round = round
        self._events = events

    async def record(self, entry: StepEntry) -> None:
        """Write the entry to the chain and commit."""
        async with self._factory() as session, session.begin():
            await step_log.append(
                session,
                work_item_id=self._work_item_id,
                stage=self._stage,
                round=self._round,
                kind=entry.kind,
                input=entry.input,
                rationale=entry.rationale,
                decision=entry.decision,
                output=entry.output,
            )
            data = step_event_data(self._stage, entry) if self._events else None
            item = await session.get(WorkItem, self._work_item_id) if data is not None else None
            if data is not None and item is not None:
                await outbox.emit(session, item, EventType.STEP, data)


@dataclass(frozen=True)
class AgentRuntime:
    """The model client, the step sink and the budgets: what a stage hands to `run_stage`."""

    llm: LLMClient
    sink: StepSink
    limits: AgentLimits


def build_runtime(
    settings: Settings,
    llm: LLMClient,
    factory: async_sessionmaker[AsyncSession],
    *,
    work_item_id: uuid.UUID,
    stage: str,
    round: int,
    limits: AgentLimits | None = None,
) -> AgentRuntime:
    """The production runtime for one stage run: limits from settings (or the stage's own), steps into the database."""
    return AgentRuntime(
        llm=llm,
        sink=DbStepSink(factory, work_item_id, stage, round),
        limits=limits or AgentLimits.from_settings(settings),
    )
