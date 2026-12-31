"""Talking an incident's solution through with the agent (story 27a, decision G36).

A person writes; the agent answers in one turn (`chat_turn`, run by ChatTurnWorkflow). It:
- takes what they say as facts about their situation ("this is a full-refresh table", "we can't
  reload today"), and may ask a question back;
- may look things up first with the investigation loop's read-only tools (the log window, the
  baseline, similar incidents, the knowledge base, recent incidents): the turn enters the same
  graph at the loop (G21), at most CHAT_MAX_TOOL_STEPS steps and CHAT_TURN_SECONDS;
- prepares a **new solution version** when it has enough. Every version passes the same
  validation (G26): allowed actions only, real citations, nothing sensitive; a version failing
  twice is stored as rejected and never shown. A new plan needs a new approval: the chat runs
  nothing.

Messages are redacted and audited (CHAT_MESSAGE). The agent's message keeps the tool steps it
took (names and digests), and the person's messages are linked to the version they shaped.
"""

import hashlib
import json
import time
import uuid
from datetime import UTC, datetime
from typing import Any

from aegis_redaction import Redactor
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio import activity

from app.ai.gateway import LLMGateway
from app.core.config import settings
from app.detection.activities import agent_paused
from app.models.incident import TERMINAL_STATES, Incident
from app.models.solution import IncidentSolution, SolutionMessage
from app.repositories.audit_repo import AuditRepository
from app.solution.activities import DIAGNOSE_ACTOR, DIAGNOSE_AGENT, Drafted, SolutionActivities
from app.solution.context import SolutionContext, gather_context
from app.solution.graph import INVESTIGATE, build_graph
from app.solution.types import ChatTurnOutcome, ChatTurnRequest, SolutionRequest
from app.solution.validate import validate_draft

# The conversation the agent reads, at most: the latest messages.
HISTORY = 20
# Kept back from the turn's budget for recording it.
RECORD_HEADROOM_SECONDS = 3


def _digest(value: Any) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def shown_solution(row: IncidentSolution | None) -> dict[str, Any] | None:
    """The solution shown now, as the agent reads it."""
    if row is None:
        return None
    return {
        "version": row.version,
        "source": row.source,
        "cause": row.cause,
        "steps": row.steps,
        "risks": row.risks,
        "recommended_actions": [step["code"] for step in row.recommended_plan],
    }


async def next_seq(session: AsyncSession, incident_id: uuid.UUID) -> int:
    last = (
        await session.execute(
            select(func.coalesce(func.max(SolutionMessage.seq), 0)).where(
                SolutionMessage.incident_id == incident_id
            )
        )
    ).scalar_one()
    return int(last) + 1


class ChatActivities:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        solutions: SolutionActivities,
        *,
        turn_seconds: float | None = None,
        max_tool_steps: int | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.solutions = solutions
        self.turn_seconds = turn_seconds or settings.chat_turn_seconds
        self.max_tool_steps = (
            settings.chat_max_tool_steps if max_tool_steps is None else max_tool_steps
        )
        self.redactor = Redactor()

    @activity.defn(name="chat_turn")
    async def chat_turn(self, request: ChatTurnRequest) -> ChatTurnOutcome:
        incident_id = uuid.UUID(request.incident_id)
        started_at, started = datetime.now(UTC), time.monotonic()
        async with self.session_factory() as session:
            incident = await session.get(Incident, incident_id)
            if incident is None or incident.status in TERMINAL_STATES:
                return ChatTurnOutcome(replied=False, reason="incident_closed")
            messages = list(
                (
                    await session.execute(
                        select(SolutionMessage)
                        .where(SolutionMessage.incident_id == incident_id)
                        .order_by(SolutionMessage.seq)
                    )
                ).scalars()
            )
            if not messages or str(messages[-1].id) != request.message_id:
                # Already answered (a retried activity), or a later message took its turn.
                return ChatTurnOutcome(replied=False, reason="already_answered")
            current = (
                await session.execute(
                    select(IncidentSolution)
                    .where(
                        IncidentSolution.incident_id == incident_id,
                        IncidentSolution.rejected.is_(False),
                    )
                    .order_by(IncidentSolution.version.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            paused = await agent_paused(
                session, DIAGNOSE_AGENT, incident.product, incident.environment
            )
        chat = [{"role": m.role, "text": m.text} for m in messages[-HISTORY:]]

        context = await gather_context(self.session_factory, self.solutions.knowledge, incident_id)
        if context is None:
            return ChatTurnOutcome(replied=False, reason="incident_missing")
        drafted = Drafted(context, path="chat")
        llm = await self.solutions.gateway()
        if paused:
            reply = "The Diagnose agent is paused in Governance, so it can't answer now."
        elif llm.config.provider == "none":
            reply = (
                "No AI model is linked to the Diagnose agent, so it can't answer; an Admin "
                "chooses one in the console."
            )
        elif llm.breaker.open:
            reply = "The model is unavailable right now; try again in a minute."
        else:
            reply = await self._turn(llm, context, chat, shown_solution(current), drafted, started)

        async def write_reply(session: AsyncSession, version: int | None) -> None:
            text = self.redactor.redact_text(reply)[:1500]
            seq = await next_seq(session, incident_id)
            message = SolutionMessage(
                id=uuid.uuid4(),
                incident_id=incident_id,
                seq=seq,
                role="agent",
                text=text,
                tool_calls=[
                    {"tool": c["tool"], "digest": _digest([c["arguments"], c["result"]])}
                    for c in drafted.calls
                ],
                solution_version=version,
                given_by=DIAGNOSE_ACTOR.name,
            )
            session.add(message)
            if version is not None:
                # The person's inputs stay with the version they shaped.
                await session.execute(
                    update(SolutionMessage)
                    .where(
                        SolutionMessage.incident_id == incident_id,
                        SolutionMessage.role == "person",
                        SolutionMessage.solution_version.is_(None),
                    )
                    .values(solution_version=version)
                )
            await AuditRepository(session).append_block(
                "CHAT_MESSAGE",
                {
                    "seq": seq,
                    "role": "agent",
                    "solution_version": version,
                    "tool_calls": [c["tool"] for c in drafted.calls],
                    "text_digest": _digest(text),
                },
                actor=DIAGNOSE_ACTOR,
                target_type="incident",
                target_id=str(incident_id),
            )

        if drafted.draft is not None or drafted.rejected is not None:
            outcome = await self.solutions._record(
                SolutionRequest(incident_id=request.incident_id, trigger="chat"),
                drafted,
                started_at,
                started,
                fallback=False,
                within=write_reply,
            )
            shown = outcome.version if drafted.draft is not None else None
            return ChatTurnOutcome(replied=True, reason=outcome.reason, version=shown)
        async with self.session_factory() as session:
            await write_reply(session, None)
            await session.commit()
        return ChatTurnOutcome(replied=True, reason=drafted.reason or "answered")

    async def _turn(
        self,
        llm: LLMGateway,
        context: SolutionContext,
        chat: list[dict[str, str]],
        current: dict[str, Any] | None,
        drafted: Drafted,
        started: float,
    ) -> str:
        """The agent's answer; fills `drafted` with a valid version or a rejected one."""

        async def gather() -> SolutionContext:
            return context

        graph = build_graph(llm, gather, tools=self.solutions.tools, max_steps=self.max_tool_steps)
        state: dict[str, Any] = {
            "context": context,
            "path": INVESTIGATE,
            "deadline": started + self.turn_seconds - RECORD_HEADROOM_SECONDS,
            "chat": chat,
            "current": current,
        }
        for attempt in (1, 2):
            state = await graph.ainvoke(state, {"recursion_limit": 4 * self.max_tool_steps + 12})
            if attempt == 1:
                drafted.calls = list(state.get("calls") or [])
                drafted.steps += [
                    (f"tool:{c['tool']}", c["latency_ms"], {"arguments": c["arguments"]})
                    for c in drafted.calls
                ]
            answer = state.get("draft")
            if answer is None:
                drafted.reason = str(state.get("unavailable") or "unavailable")
                return f"I can't answer right now (the model is {drafted.reason})."
            drafted.model = state.get("model")
            drafted.steps.append(("model_reply", state.get("drafted_ms", 0), answer))
            solution = answer.get("solution")
            if not answer["ready"] or solution is None:
                drafted.reason = "asked_back"
                return str(answer["message"])
            checked = validate_draft(solution, context, min_citations=self.solutions.min_citations)
            drafted.steps.append(("validate", 0, checked.error or "ok"))
            if checked.error is None:
                drafted.draft, drafted.validation = solution, checked
                drafted.reason = "prepared"
                return str(answer["message"])
            if attempt == 2:
                drafted.rejected = {"draft": solution, "validation": checked}
                drafted.reason = "rejected"
                return (
                    "I couldn't prepare a version that passes the checks "
                    f"({checked.error}). Tell me more, or ask for another proposal."
                )
            state = {**state, "feedback": checked.error, "draft": None}
        return "I couldn't answer."
