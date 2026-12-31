"""A test dispatcher that runs dispatched work in order, and a harness around the orchestrator.

Stage runs and graph wake-ups run through the work item's LangGraph graph (on the real PostgreSQL checkpointer), with
deciders that follow the default rules (`tests.fakes.supervisor.V5Supervisor`, `V5Lead`) unless a test sets others.
"""

from __future__ import annotations

import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import StageRunStatus
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.graph.flow import LeadPort, SupervisorPort
from aegis_sdlc.graph.runner import resume_graph, run_graph_for_stage
from aegis_sdlc.models.tables import StageRun, WorkItem, WorkItemEvent
from aegis_sdlc.pipeline import service
from aegis_sdlc.pipeline.outcomes import Signal, StageOutcome, dump_signal, parse_signal
from aegis_sdlc.schemas.work_items import WorkItemRequest
from aegis_sdlc.services.intake import run_checks, submit
from tests.agent_helpers import ScriptedLLM
from tests.fakes.stages import ScriptedStages
from tests.fakes.supervisor import V5Lead, V5Supervisor
from tests.support import CLIENT_ID, FakeAdapter, valid_request


@dataclass(frozen=True)
class _Admit:
    pass


@dataclass(frozen=True)
class _RunStage:
    stage_run_id: uuid.UUID


@dataclass(frozen=True)
class _ApplySignal:
    work_item_id: uuid.UUID
    signal_json: str


@dataclass(frozen=True)
class _Resume:
    work_item_id: uuid.UUID


@dataclass
class InlineDispatcher:
    """Queues what would be enqueued; `drain` runs it in order, so there is no recursion.

    Work done while draining may enqueue more, which is picked up by the same drain. A graph wake-up with a delay (a
    decider's model failed) is recorded, not run.
    """

    queue: deque[_Admit | _RunStage | _ApplySignal | _Resume] = field(default_factory=deque)
    supervisor: SupervisorPort = field(default_factory=V5Supervisor)
    lead: LeadPort = field(default_factory=V5Lead)
    delayed_resumes: list[tuple[uuid.UUID, int]] = field(default_factory=list)
    deliveries: list[str] = field(default_factory=list)
    intake_checks: list[uuid.UUID] = field(default_factory=list)
    workspace_releases: list[uuid.UUID] = field(default_factory=list)
    github_events: list[tuple[str, str, str]] = field(default_factory=list)
    host_events: list[tuple[str, str, str, str]] = field(default_factory=list)

    def enqueue_intake_check(self, work_item_id: uuid.UUID) -> None:
        self.intake_checks.append(work_item_id)

    def enqueue_event_delivery(self, event_id: str) -> None:
        self.deliveries.append(event_id)

    def enqueue_workspace_release(self, work_item_id: uuid.UUID) -> None:
        self.workspace_releases.append(work_item_id)

    def enqueue_github_event(self, delivery_id: str, event: str, payload_json: str) -> None:
        self.github_events.append((delivery_id, event, payload_json))

    def enqueue_host_event(self, provider: str, delivery_id: str, event: str, payload_json: str) -> None:
        self.host_events.append((provider, delivery_id, event, payload_json))

    def enqueue_admit(self) -> None:
        self.queue.append(_Admit())

    def enqueue_stage_run(self, stage_run_id: uuid.UUID) -> None:
        self.queue.append(_RunStage(stage_run_id))

    def enqueue_signal(self, work_item_id: uuid.UUID, signal_json: str) -> None:
        self.queue.append(_ApplySignal(work_item_id, signal_json))

    def enqueue_graph_resume(self, work_item_id: uuid.UUID, delay_seconds: int = 0) -> None:
        if delay_seconds > 0:
            self.delayed_resumes.append((work_item_id, delay_seconds))
            return
        self.queue.append(_Resume(work_item_id))

    async def wake(self, factory: async_sessionmaker[AsyncSession], settings: Settings) -> None:
        """Run only the queued graph wake-ups (what a signal set off), leaving admissions and runs queued."""
        while resumes := [job for job in self.queue if isinstance(job, _Resume)]:
            for job in resumes:
                self.queue.remove(job)
                await resume_graph(
                    factory,
                    work_item_id=job.work_item_id,
                    llm=ScriptedLLM([]),
                    settings=settings,
                    dispatcher=self,
                    supervisor=self.supervisor,
                    lead=self.lead,
                )

    @property
    def admits_queued(self) -> int:
        return sum(isinstance(job, _Admit) for job in self.queue)

    async def drain(
        self,
        factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        stages: ScriptedStages,
        now: datetime | None = None,
    ) -> None:
        while self.queue:
            job = self.queue.popleft()
            if isinstance(job, _Admit):
                await service.admit(factory, settings=settings, dispatcher=self, now=now)
            elif isinstance(job, _RunStage):
                await run_graph_for_stage(
                    factory,
                    stage_run_id=job.stage_run_id,
                    registry=stages.registry(),
                    llm=ScriptedLLM([]),
                    settings=settings,
                    dispatcher=self,
                    supervisor=self.supervisor,
                    lead=self.lead,
                )
            elif isinstance(job, _Resume):
                await resume_graph(
                    factory,
                    work_item_id=job.work_item_id,
                    llm=ScriptedLLM([]),
                    settings=settings,
                    dispatcher=self,
                    supervisor=self.supervisor,
                    lead=self.lead,
                )
            else:
                await service.on_signal(
                    factory,
                    work_item_id=job.work_item_id,
                    signal=parse_signal(job.signal_json),
                    settings=settings,
                    dispatcher=self,
                    now=now,
                )


@dataclass
class Harness:
    """The orchestrator wired to fake stages, an inline dispatcher and the compose database."""

    factory: async_sessionmaker[AsyncSession]
    settings: Settings
    stages: ScriptedStages
    dispatcher: InlineDispatcher = field(default_factory=InlineDispatcher)
    _keys: int = 0

    async def accept(self, **overrides: JsonValue) -> uuid.UUID:
        """Submit an item and run intake on it; it ends up `ACCEPTED`, queued for planning."""
        self._keys += 1
        async with self.factory() as session:
            result = await submit(
                session,
                client_id=CLIENT_ID,
                idempotency_key=f"key-{self._keys}",
                # one approval starts one work item: each accepted item gets its own (the first is APPR-1)
                request=WorkItemRequest.model_validate(
                    valid_request(**{"approval_id": f"APPR-{self._keys}", **overrides})
                ),
            )
            await session.commit()
        event_id = await run_checks(
            self.factory, work_item_id=result.item.id, adapter=FakeAdapter(), settings=self.settings
        )
        assert event_id is not None
        self.dispatcher.enqueue_event_delivery(event_id)
        self.dispatcher.enqueue_admit()
        return result.item.id

    async def drain(self) -> None:
        await self.dispatcher.drain(self.factory, self.settings, self.stages)

    async def wake(self) -> None:
        """Let the Supervisor decide on the signals kept for the items' graphs (nothing it queues runs)."""
        await self.dispatcher.wake(self.factory, self.settings)

    async def apply(self, item_id: uuid.UUID, signal: Signal) -> None:
        """Apply a signal now, without running what it sets off."""
        await service.on_signal(
            self.factory,
            work_item_id=item_id,
            signal=signal,
            settings=self.settings,
            dispatcher=self.dispatcher,
        )

    async def signal(self, item_id: uuid.UUID, signal: Signal) -> None:
        """Deliver a signal the way the task does (queued, JSON) and run everything it sets off."""
        self.dispatcher.enqueue_signal(item_id, dump_signal(signal))
        await self.drain()

    async def admit(self) -> list[uuid.UUID]:
        """One admit pass, without running what it admits."""
        return await service.admit(self.factory, settings=self.settings, dispatcher=self.dispatcher)

    async def report(self, item_id: uuid.UUID, outcome: StageOutcome) -> bool:
        """Deliver an outcome for the item's current run, as if its runner had just finished."""
        item = await self.item(item_id)
        assert item.current_stage_run_id is not None
        async with self.factory() as session, session.begin():
            await session.execute(
                sa.update(StageRun)
                .where(StageRun.id == item.current_stage_run_id)
                .values(status=StageRunStatus.RUNNING.value)
            )
        return await service.on_stage_result(
            self.factory,
            stage_run_id=item.current_stage_run_id,
            outcome=outcome,
            settings=self.settings,
            dispatcher=self.dispatcher,
        )

    async def mark_running(self, item_id: uuid.UUID, deadline_at: datetime) -> uuid.UUID:
        """Start the item's current run by hand, with this deadline; returns the run id."""
        item = await self.item(item_id)
        assert item.current_stage_run_id is not None
        async with self.factory() as session, session.begin():
            await session.execute(
                sa.update(StageRun)
                .where(StageRun.id == item.current_stage_run_id)
                .values(status=StageRunStatus.RUNNING.value, started_at=deadline_at, deadline_at=deadline_at)
            )
        return item.current_stage_run_id

    async def item(self, item_id: uuid.UUID) -> WorkItem:
        async with self.factory() as session:
            item = await session.get(WorkItem, item_id)
            assert item is not None
            return item

    async def runs(self, item_id: uuid.UUID) -> list[StageRun]:
        async with self.factory() as session:
            rows = await session.scalars(
                sa.select(StageRun).where(StageRun.work_item_id == item_id).order_by(StageRun.dispatched_at)
            )
            return list(rows.all())

    async def events(self, item_id: uuid.UUID) -> list[tuple[str, dict[str, JsonValue]]]:
        """`(type, data)` of the item's events, oldest first."""
        async with self.factory() as session:
            rows = await session.execute(
                sa.select(WorkItemEvent.type, WorkItemEvent.payload)
                .where(WorkItemEvent.work_item_id == item_id)
                .order_by(WorkItemEvent.event_id)
            )
            return [(row.type, row.payload["data"]) for row in rows]

    async def decisions(self, item_id: uuid.UUID) -> list[str]:
        async with self.factory() as session:
            rows = await session.scalars(
                sa.text("SELECT decision FROM step_log WHERE work_item_id = :id ORDER BY id"),
                {"id": item_id},
            )
            return list(rows.all())
