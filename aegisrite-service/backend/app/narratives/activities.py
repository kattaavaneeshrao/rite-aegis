"""Health commentary and shift reports (console plan C7; stories C-07, C-08), written by the
Assistant agent with its model (the one an Admin linked to it), from facts only.

- A commentary is written every COMMENTARY_EVERY_MINUTES for each environment with anything
  going on (lines in the last hour, or an open incident); one whose facts haven't changed since
  the last written commentary isn't written again.
- A shift report covers the last SHIFT_REPORT_EVERY_HOURS, on that schedule or when an Admin or
  Operator asks.

When the Assistant agent is paused there, or its model can't answer, the row says so and carries
no text: nothing is made up in its place.
"""

import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, union
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio import activity

from app.ai.gateway import Completion, LLMGateway, Message
from app.ai.models import model_gateways
from app.ai.providers import ProviderRequest
from app.core.config import settings
from app.detection.activities import agent_paused
from app.models.incident import TERMINAL_STATES, Incident
from app.models.narrative import HealthCommentary, ShiftReport
from app.models.signal_state import SignalLine
from app.narratives.facts import digest, gather_facts
from app.narratives.types import CommentaryRequest, ReportRequest
from app.prompts import render
from app.services.agent_runs import RunStep, activity_workflow_id, record_agent_run

# The health commentary and shift reports are the Assistant agent's (19 Oct).
ASSISTANT_AGENT = "assistant"
COMMENTARY_TASK = "narrative.commentary"
REPORT_TASK = "narrative.shift_report"
ACTIVE_WINDOW = timedelta(hours=1)
COMMENTARY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["summary", "highlights"],
    "properties": {
        "summary": {"type": "string", "minLength": 1, "maxLength": 800},
        "highlights": {
            "type": "array",
            "maxItems": 4,
            "items": {"type": "string", "minLength": 1, "maxLength": 240},
        },
    },
}
REPORT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["summary", "action_items"],
    "properties": {
        "summary": {"type": "string", "minLength": 1, "maxLength": 2000},
        "action_items": {
            "type": "array",
            "maxItems": 6,
            "items": {"type": "string", "minLength": 1, "maxLength": 240},
        },
    },
}


def _stub_commentary(request: ProviderRequest) -> dict[str, Any]:
    return {"summary": "Stand-in model (stub): no real analysis of the facts.", "highlights": []}


def _stub_report(request: ProviderRequest) -> dict[str, Any]:
    return {"summary": "Stand-in model (stub): no real analysis of the shift.", "action_items": []}


STUB_RESPONDERS: dict[str, Callable[[ProviderRequest], Any]] = {
    COMMENTARY_TASK: _stub_commentary,
    REPORT_TASK: _stub_report,
}


class NarrativeActivities:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        llm: LLMGateway | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.session_factory = session_factory
        self._llm = llm
        self._now = now

    async def gateway(self) -> LLMGateway:
        """The model an Admin linked to the Assistant agent (stories M-05, C-07)."""
        if self._llm is not None:
            return self._llm
        return await model_gateways().for_agent(ASSISTANT_AGENT, responders=STUB_RESPONDERS)

    async def environments(
        self, product: str | None, environment: str | None, since: datetime
    ) -> list[tuple[str, str]]:
        if product and environment:
            return [(product, environment)]
        logged = select(SignalLine.product, SignalLine.environment).where(SignalLine.time >= since)
        open_ = select(Incident.product, Incident.environment).where(
            Incident.status.not_in(TERMINAL_STATES)
        )
        async with self.session_factory() as session:
            rows = (await session.execute(union(logged, open_))).tuples().all()
        return sorted({(p, e) for p, e in rows if product is None or p == product})

    async def _record_run(
        self,
        capability: str,
        product: str,
        environment: str,
        started_at: datetime,
        written: tuple[str, dict[str, Any] | None, str | None, str | None],
        facts: dict[str, Any],
    ) -> None:
        """The writing in the Assistant agent's run history (so the Agents page counts it): one
        run with one step; the model's answer carries no separate reasoning, so none is kept."""
        outcome, answer, _model, reason = written
        ended_at = datetime.now(UTC)
        async with self.session_factory() as session:
            await record_agent_run(
                session,
                ASSISTANT_AGENT,
                capability=capability,
                product=product,
                environment=environment,
                workflow_id=activity_workflow_id(capability),
                trigger="schedule_or_request",
                completed=answer is not None,
                outcome=outcome,
                started_at=started_at,
                ended_at=ended_at,
                steps=[
                    RunStep(
                        "write",
                        int((ended_at - started_at).total_seconds() * 1000),
                        input=facts,
                        output=answer if answer is not None else reason,
                    )
                ],
            )
            await session.commit()

    async def _write(
        self, task: str, prompt: str, schema: dict[str, Any], facts: dict[str, Any], **values: str
    ) -> tuple[str, dict[str, Any] | None, str | None, str | None]:
        """(status, answer, model, reason)."""
        llm = await self.gateway()
        messages = [
            Message.system(render(prompt, **values)),
            Message.data("facts", json.dumps(facts, indent=1, default=str)),
        ]
        result = await llm.complete_structured(
            task, messages, schema, timeout=settings.solution_budget_seconds, answer=True
        )
        if isinstance(result, Completion):
            return "written", result.value, result.model or llm.config.name, None
        return (
            "unavailable",
            None,
            llm.config.name or None,
            f"{result.reason}: {result.detail}"[:300],
        )

    @activity.defn(name="write_commentary")
    async def write_commentary(self, request: CommentaryRequest) -> int:
        now = self._now()
        written = 0
        for product, environment in await self.environments(
            request.product, request.environment, now - ACTIVE_WINDOW
        ):
            async with self.session_factory() as session:
                facts = await gather_facts(
                    session, product, environment, since=now - ACTIVE_WINDOW, now=now
                )
                last = await session.scalar(
                    select(HealthCommentary)
                    .where(
                        HealthCommentary.product == product,
                        HealthCommentary.environment == environment,
                    )
                    .order_by(HealthCommentary.created_at.desc())
                    .limit(1)
                )
                paused = await agent_paused(session, ASSISTANT_AGENT, product, environment)
            facts_digest = digest(facts)
            unchanged = (
                last is not None and last.status == "written" and last.facts_digest == facts_digest
            )
            if unchanged and not request.force:
                continue  # nothing changed since the last one, and nobody asked for another
            row = HealthCommentary(
                id=uuid.uuid4(),
                product=product,
                environment=environment,
                facts_digest=facts_digest,
                created_at=now,
                highlights=[],
            )
            if paused:
                row.status, row.reason = "paused", "The Assistant agent is paused here"
            else:
                run_started = datetime.now(UTC)
                status, answer, model, reason = await self._write(
                    COMMENTARY_TASK,
                    "assistant/narratives/commentary",
                    COMMENTARY_SCHEMA,
                    facts,
                    product=product,
                    environment=environment,
                )
                await self._record_run(
                    "write_commentary",
                    product,
                    environment,
                    run_started,
                    (status, answer, model, reason),
                    facts,
                )
                row.status, row.model, row.reason = status, model, reason
                if answer is not None:
                    row.text, row.highlights = answer["summary"], list(answer["highlights"])
            async with self.session_factory() as session:
                session.add(row)
                await session.commit()
            written += 1
        return written

    @activity.defn(name="write_shift_report")
    async def write_shift_report(self, request: ReportRequest) -> list[str]:
        now = self._now()
        since = now - timedelta(hours=request.period_hours)
        ids: list[str] = []
        for product, environment in await self.environments(
            request.product, request.environment, since
        ):
            async with self.session_factory() as session:
                facts = await gather_facts(session, product, environment, since=since, now=now)
                paused = await agent_paused(session, ASSISTANT_AGENT, product, environment)
            row = ShiftReport(
                id=uuid.uuid4(),
                product=product,
                environment=environment,
                period_start=since,
                period_end=now,
                facts=facts,
                requested_by=request.requested_by,
                created_at=now,
                action_items=[],
            )
            if paused:
                row.status, row.reason = "paused", "The Assistant agent is paused here"
            else:
                run_started = datetime.now(UTC)
                status, answer, model, reason = await self._write(
                    REPORT_TASK,
                    "assistant/narratives/shift_report",
                    REPORT_SCHEMA,
                    facts,
                    product=product,
                    environment=environment,
                    period_start=f"{since:%Y-%m-%d %H:%M}",
                    period_end=f"{now:%Y-%m-%d %H:%M}",
                )
                await self._record_run(
                    "write_shift_report",
                    product,
                    environment,
                    run_started,
                    (status, answer, model, reason),
                    facts,
                )
                row.status, row.model, row.reason = status, model, reason
                if answer is not None:
                    row.summary, row.action_items = answer["summary"], list(answer["action_items"])
            async with self.session_factory() as session:
                session.add(row)
                await session.commit()
            ids.append(str(row.id))
        return ids
