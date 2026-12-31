"""SolutionWorkflow's activity: draft, validate and store an incident's solution (story 22).

`draft_solution`, within SOLUTION_BUDGET_SECONDS:
1. skips an incident that closed or is still Suspected (G25: confirmed first);
2. runs the solution graph (gather, route, draft) unless the Diagnose agent is paused;
3. validates the draft outside the graph (G26). A failed draft is retried once with the error,
   then stored as rejected with a SOLUTION_REJECTED block and never shown (AC8);
4. when there is no valid draft (model down, slow, paused or rejected), stores the catalog's
   workaround and plan instead, marked "AI explanation unavailable" (G27). The proposal still
   comes from the catalog, so the incident never waits on the model;
5. writes DIAGNOSE_STARTED to the timeline first and DIAGNOSE_COMPLETED with the draft (Aegis v2
   B3: Diagnose runs first on every incident; Planning waits for it, up to `diagnose_seconds`);
   the draft's `scope` (affected boxes, related incidents, suggested merge) is worked out by
   code while the context is gathered, and `diagnose_timed_out` is set when Planning went ahead
   before this was ready;
6. records the draft as the next version in `incident_solutions`, with a timeline entry, a
   SOLUTION_PROPOSED block and the agent run, in one transaction.

It never raises for a model or kb problem.
"""

import hashlib
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio import activity

from app.ai.gateway import LLMGateway
from app.ai.models import model_gateways
from app.ai.usage import incident_usage
from app.core.config import settings
from app.core.metrics import SOLUTION_REJECTED, SOLUTION_SECONDS
from app.detection.activities import agent_paused
from app.knowledge import KnowledgeService
from app.models.agent import Agent, AgentRun, AgentStep
from app.models.incident import TERMINAL_STATES, Incident
from app.models.incident_event import IncidentEvent
from app.models.solution import IncidentSolution
from app.repositories.audit_repo import AuditRepository
from app.repositories.incident_event_repo import IncidentTimeline
from app.schemas.audit import AuditActor
from app.services.agent_runs import clean_rationale
from app.services.owners import find_owner
from app.solution.context import SolutionContext, gather_context
from app.solution.draft import STUB_RESPONDERS
from app.solution.graph import build_graph
from app.solution.titles import display_title
from app.solution.tools import InvestigationTools
from app.solution.types import SolutionOutcome, SolutionRequest
from app.solution.validate import Validation, validate_draft
from app.workflows.lifecycle import is_component_down, solution_workflow_id

logger = logging.getLogger(__name__)
DIAGNOSE_AGENT = "diagnose"
DIAGNOSE_ACTOR = AuditActor.system("aegis-diagnose")
UNAVAILABLE = "AI explanation unavailable"
DIAGNOSE_EVENTS = ("DIAGNOSE_STARTED", "DIAGNOSE_COMPLETED", "DIAGNOSE_TIMED_OUT")
# Kept back from the budget for recording the draft.
RECORD_HEADROOM_SECONDS = 3


@dataclass
class Drafted:
    """What the graph produced, valid or not, and the run's steps for the registry."""

    context: SolutionContext | None
    path: str = "straight"
    draft: dict[str, Any] | None = None
    validation: Validation | None = None
    rejected: dict[str, Any] | None = None  # the draft that failed twice, and why
    reason: str | None = None  # why there is no valid draft
    model: str | None = None
    steps: list[tuple[str, int, Any]] = field(default_factory=list)
    # The investigation loop's steps (story 23): tool, arguments, reason, what it found.
    calls: list[dict[str, Any]] = field(default_factory=list)
    # Lines the gateway found reading like instructions to a model: kept with the solution,
    # as Detection keeps them, so a person can see what was attempted (review S3-05).
    flagged: list[str] = field(default_factory=list)


def _digest(value: Any) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _rationale(step_type: str, output: Any, call_reason: str | None) -> str | None:
    """The reasoning behind a step, cleaned for storage: why the agent made a tool call; a draft's
    reasoning, or else its cause summary; the explanation in a chat reply. None for the rest."""
    if step_type.startswith("tool:"):
        return clean_rationale(call_reason)
    if step_type in ("model_draft", "model_reply") and isinstance(output, dict):
        for key in ("reasoning", "cause", "message"):
            if isinstance(output.get(key), str):
                return clean_rationale(output[key])
    return None


def _screened(flagged: list[str]) -> list[dict[str, Any]]:
    """A note among the checks, not a failure: the lines were quoted as data, never followed."""
    if not flagged:
        return []
    return [
        {"check": "instruction_like_lines", "ok": True, "detail": " | ".join(flagged[:5])[:1000]}
    ]


def _citations(draft: dict[str, Any], context: SolutionContext) -> list[dict[str, Any]]:
    by_id = {p.citation_id: p for p in context.knowledge.passages}
    return [
        {
            "id": c,
            "kind": by_id[c].kind,
            "ref": by_id[c].ref,
            "title": by_id[c].title,
            # What it says, so the page can open the passage (story 26).
            "content": by_id[c].content[:1200],
        }
        for c in draft["citations"]
        if c in by_id
    ]


def _recommended(codes: list[str], context: SolutionContext) -> list[dict[str, Any]]:
    """The recommended codes as plan steps, with the parameters the proposal fills. For an
    unknown anomaly they are the catalog's options, each for a person to approve."""
    steps = {step["code"]: step for step in [*context.options, *context.plan]}
    return [
        {
            "code": code,
            "parameters": steps[code]["parameters"] if code in steps else {},
            "preview": steps[code]["preview"] if code in steps else code,
            "needs_approval": bool(steps.get(code, {}).get("needs_approval", False)),
        }
        for code in codes
    ]


def _investigation(draft: dict[str, Any], drafted: "Drafted") -> dict[str, Any] | None:
    """What the investigation found and how (story 23), for the incident page."""
    if drafted.path not in ("investigate", "chat"):
        return None
    return {
        "timeline": list(draft.get("timeline", [])),
        "likely_causes": list(draft.get("likely_causes", [])),
        "tool_calls": [
            {k: call[k] for k in ("tool", "arguments", "reason", "latency_ms")}
            | {"found": str(call["result"])[:500]}
            for call in drafted.calls
        ],
    }


async def _diagnose_timed_out(session: AsyncSession, incident_id: uuid.UUID) -> bool:
    """Planning went ahead before this diagnosis: the timeline already says DIAGNOSE_TIMED_OUT."""
    found = await session.scalar(
        select(func.count())
        .select_from(IncidentEvent)
        .where(IncidentEvent.incident_id == incident_id, IncidentEvent.type == "DIAGNOSE_TIMED_OUT")
    )
    return bool(found)


class SolutionActivities:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        llm: LLMGateway | None = None,
        knowledge: KnowledgeService | None = None,
        budget_seconds: float | None = None,
        min_citations: int | None = None,
        max_tool_steps: int | None = None,
    ) -> None:
        self.session_factory = session_factory
        self._llm = llm
        self.knowledge = knowledge or KnowledgeService(session_factory)
        self.budget_seconds = budget_seconds or settings.solution_budget_seconds
        self.min_citations = min_citations or settings.solution_min_citations
        self.max_tool_steps = (
            settings.solution_max_tool_steps if max_tool_steps is None else max_tool_steps
        )
        self.tools = InvestigationTools(session_factory, self.knowledge)

    async def gateway(self) -> LLMGateway:
        """The model an Admin linked to the Diagnose agent, read again as it changes (M-05)."""
        if self._llm is not None:
            return self._llm
        return await model_gateways().for_agent(DIAGNOSE_AGENT, responders=STUB_RESPONDERS)

    @activity.defn(name="draft_solution")
    async def draft_solution(self, request: SolutionRequest) -> SolutionOutcome:
        incident_id = uuid.UUID(request.incident_id)
        started_at = datetime.now(UTC)
        started = time.monotonic()
        async with self.session_factory() as session:
            incident = await session.get(Incident, incident_id)
            if incident is None or incident.status in TERMINAL_STATES:
                return SolutionOutcome(recorded=False, reason="incident_closed")
            if incident.status == "SUSPECTED":
                return SolutionOutcome(recorded=False, reason="suspected")
            paused = await agent_paused(
                session, DIAGNOSE_AGENT, incident.product, incident.environment
            )
        await self._note_started(incident_id, request.trigger)

        deadline = started + self.budget_seconds - RECORD_HEADROOM_SECONDS
        if paused:
            drafted = Drafted(
                await gather_context(
                    self.session_factory, self.knowledge, incident_id, request.failed_attempt
                ),
                reason="paused",
            )
        else:
            drafted = await self._draft(incident_id, deadline, request.failed_attempt)
        if drafted.context is None:
            return SolutionOutcome(recorded=False, reason="incident_missing")
        outcome = await self._record(request, drafted, started_at, started)
        SOLUTION_SECONDS.labels(outcome.source).observe(time.monotonic() - started)
        return outcome

    async def _note_started(self, incident_id: uuid.UUID, trigger: str) -> None:
        """DIAGNOSE_STARTED on the timeline, once per run: a retried activity doesn't repeat it."""
        async with self.session_factory() as session:
            timeline = IncidentTimeline(session)
            incident = await timeline.lock(incident_id)
            if incident is None or incident.status in TERMINAL_STATES:
                return
            last = (
                await session.execute(
                    select(IncidentEvent)
                    .where(
                        IncidentEvent.incident_id == incident_id,
                        IncidentEvent.type.in_(DIAGNOSE_EVENTS),
                    )
                    .order_by(IncidentEvent.seq.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if (
                last is not None
                and last.type == "DIAGNOSE_STARTED"
                and last.data.get("trigger") == trigger
            ):
                return
            await timeline.append(
                incident_id, "DIAGNOSE_STARTED", actor=DIAGNOSE_ACTOR, data={"trigger": trigger}
            )
            await session.commit()

    async def _draft(
        self,
        incident_id: uuid.UUID,
        deadline: float,
        failed_attempt: dict[str, Any] | None = None,
    ) -> Drafted:
        llm = await self.gateway()
        if llm.config.provider == "none" or llm.breaker.open:
            # No model linked (story M-05), or known to be down (story 14): the catalog answers
            # at once, without waiting.
            context = await gather_context(
                self.session_factory, self.knowledge, incident_id, failed_attempt
            )
            return Drafted(
                context, reason="no_model" if llm.config.provider == "none" else "model_down"
            )

        async def gather() -> SolutionContext | None:
            return await gather_context(
                self.session_factory, self.knowledge, incident_id, failed_attempt
            )

        graph = build_graph(llm, gather, tools=self.tools, max_steps=self.max_tool_steps)
        drafted = Drafted(context=None)
        state: dict[str, Any] = {"deadline": deadline}
        for attempt in (1, 2):
            with incident_usage(incident_id):
                state = await graph.ainvoke(
                    state, {"recursion_limit": 4 * self.max_tool_steps + 12}
                )
            context = state.get("context")
            drafted.context, drafted.path = context, state.get("path", drafted.path)
            if context is None:
                return drafted
            if attempt == 1:
                drafted.calls = list(state.get("calls") or [])
                drafted.steps += [
                    (f"tool:{c['tool']}", c["latency_ms"], {"arguments": c["arguments"]})
                    for c in drafted.calls
                ]
            if attempt == 1:
                drafted.steps.append(
                    (
                        "gather_context",
                        state.get("gathered_ms", 0),
                        {
                            "passages": [p.ref for p in context.knowledge.passages],
                            "past_incidents": [i.ref for i in context.past.incidents],
                            "plan": [s["code"] for s in context.plan],
                            "knowledge_note": context.knowledge.note,
                        },
                    )
                )
            drafted.flagged = sorted({*drafted.flagged, *(state.get("flagged") or [])})
            draft = state.get("draft")
            drafted.steps.append(
                ("model_draft", state.get("drafted_ms", 0), draft or state.get("unavailable"))
            )
            if draft is None:
                drafted.reason = str(state.get("unavailable") or "unavailable")
                return drafted
            drafted.model = state.get("model")
            validation = validate_draft(draft, context, min_citations=self.min_citations)
            drafted.steps.append(("validate", 0, validation.error or "ok"))
            if validation.error is None:
                drafted.draft, drafted.validation = draft, validation
                return drafted
            if attempt == 2:
                drafted.rejected = {"draft": draft, "validation": validation}
                drafted.reason = "rejected"
                return drafted
            state = {**state, "feedback": validation.error, "draft": None}
        return drafted

    async def _record(
        self,
        request: SolutionRequest,
        drafted: Drafted,
        started_at: datetime,
        started: float,
        *,
        fallback: bool = True,
        within: Callable[[AsyncSession, int | None], Awaitable[None]] | None = None,
    ) -> SolutionOutcome:
        """Store the drafts, in one transaction. Without a valid draft, the catalog's answer is
        stored instead, unless `fallback` is off (a chat turn that didn't get there). `within`
        writes the caller's own rows in the same transaction, given the version shown."""
        context = drafted.context
        if context is None:
            raise RuntimeError("the solution draft has no context")
        latency_ms = int((time.monotonic() - started) * 1000)
        async with self.session_factory() as session:
            timeline = IncidentTimeline(session)
            incident = await timeline.lock(context.incident_id)
            if incident is None or incident.status in TERMINAL_STATES:
                return SolutionOutcome(recorded=False, reason="incident_closed")
            version = int(
                (
                    await session.execute(
                        select(func.coalesce(func.max(IncidentSolution.version), 0)).where(
                            IncidentSolution.incident_id == context.incident_id
                        )
                    )
                ).scalar_one()
            )
            audit = AuditRepository(session)
            if drafted.rejected is not None:
                version += 1
                rejected: dict[str, Any] = drafted.rejected["draft"]
                failed: Validation = drafted.rejected["validation"]
                session.add(
                    self._row(
                        context,
                        version,
                        "agent",
                        rejected,
                        failed,
                        drafted,
                        latency_ms,
                        rejected=True,
                        note=failed.error,
                    )
                )
                data: dict[str, Any] = {"version": version, "reason": failed.error}
                await timeline.append(
                    context.incident_id, "SOLUTION_REJECTED", actor=DIAGNOSE_ACTOR, data=data
                )
                await audit.append_block(
                    "SOLUTION_REJECTED",
                    {**data, "checks": failed.checks, "model": drafted.model},
                    actor=DIAGNOSE_ACTOR,
                    target_type="incident",
                    target_id=str(context.incident_id),
                    reason=(failed.error or "")[:500],
                )
                SOLUTION_REJECTED.labels(
                    next((c["check"] for c in failed.checks if not c["ok"]), "unknown")
                ).inc()

            if drafted.draft is None and not fallback:
                if within is not None:
                    await within(session, None)
                await session.commit()
                return SolutionOutcome(
                    recorded=drafted.rejected is not None,
                    reason=drafted.reason or "no_draft",
                    version=version if drafted.rejected is not None else None,
                    source="",
                    rejected=drafted.rejected is not None,
                )
            version += 1
            if drafted.draft is not None and drafted.validation is not None:
                source, draft, validation, note = (
                    "agent",
                    drafted.draft,
                    drafted.validation,
                    "thin evidence" if drafted.validation.thin_evidence else None,
                )
            else:
                source, draft, validation, note = self._catalog(context, drafted.reason)
            unfilled = context.known_fault and bool(context.plan_problem)
            if (not context.known_fault or unfilled) and not draft["recommended_actions"]:
                routed = await self._route(session, timeline, incident, context)
                note = "; ".join(n for n in (note, routed) if n)
            timed_out = within is None and await _diagnose_timed_out(session, context.incident_id)
            row = self._row(
                context,
                version,
                source,
                draft,
                validation,
                drafted,
                latency_ms,
                note=note,
                diagnose_timed_out=timed_out,
            )
            session.add(row)
            if source == "agent" and not is_component_down(incident.diagnostic_pack):
                incident.display_title = display_title(row.cause) or incident.display_title
            data = {
                "version": version,
                "source": source,
                "path": drafted.path,
                "thin_evidence": row.thin_evidence,
                "citations": [c["ref"] for c in row.citations],
                "recommended": [s["code"] for s in row.recommended_plan],
                "note": note,
                "trigger": request.trigger,
            }
            await timeline.append(
                context.incident_id, "SOLUTION_PROPOSED", actor=DIAGNOSE_ACTOR, data=data
            )
            await audit.append_block(
                "SOLUTION_PROPOSED",
                {**data, "model": row.model, "latency_ms": latency_ms},
                actor=DIAGNOSE_ACTOR,
                target_type="incident",
                target_id=str(context.incident_id),
                reason=note,
            )
            if within is None:
                scope = context.scope or {}
                await timeline.append(
                    context.incident_id,
                    "DIAGNOSE_COMPLETED",
                    actor=DIAGNOSE_ACTOR,
                    data={
                        "version": version,
                        "source": source,
                        "trigger": request.trigger,
                        "late": timed_out,
                        "affected_boxes": len(scope.get("affected_boxes", [])),
                        "related_incidents": len(scope.get("related_incidents", [])),
                    },
                )
            await self._record_run(session, incident, drafted, source, started_at, request.trigger)
            if within is not None:
                await within(session, version)
            await session.commit()
        return SolutionOutcome(
            recorded=True,
            reason=drafted.reason or "drafted",
            version=version,
            source=source,
            rejected=drafted.rejected is not None,
        )

    @staticmethod
    async def _route(
        session: AsyncSession,
        timeline: IncidentTimeline,
        incident: Incident,
        context: SolutionContext,
    ) -> str:
        """Assign the incident to the owner of its box on the environment's System Map, or the
        environment's default owner, once (story M-08). Returns the note the solution shows."""
        # A known fault whose fix can't be filled in says so; an unknown one has no fix.
        lead = (
            f"Aegis recognised this fault ({incident.rule_id}) but couldn't prepare its fix "
            f"({context.plan_problem}), so a person has to decide what to do."
            if context.known_fault and context.plan_problem
            else "No known fix was found, so a person has to decide what to do."
        )
        if incident.owner:
            return f"{lead} It is with {incident.owner}."
        found = await find_owner(
            session, incident.environment_id, component=context.component, rule=incident.rule_id
        )
        component = found.box or context.component or "the product"
        owner = found.owner
        if owner is None:
            where = (
                f"on the {found.box} box" if found.box else "as the default owner, on the Aegis box"
            )
            return (
                f"{lead} "
                f"No owner is set for {component}: add one {where} of the "
                f"{incident.environment} System Map, so incidents like this reach them."
            )
        incident.owner, incident.owner_contact = owner.name, owner.contact
        data = {
            "owner": owner.name,
            "contact": owner.contact,
            "component": context.component,
            "box": found.box,
        }
        await timeline.append(
            context.incident_id, "INCIDENT_ROUTED", actor=DIAGNOSE_ACTOR, data=data
        )
        await AuditRepository(session).append_block(
            "INCIDENT_ROUTED",
            data,
            actor=DIAGNOSE_ACTOR,
            target_type="incident",
            target_id=str(context.incident_id),
            reason=f"No known fix: sent to the owner of {component} to decide",
        )
        return f"{lead} It has gone to {owner.name} ({owner.contact}), who owns {component}."

    def _catalog(
        self, context: SolutionContext, reason: str | None
    ) -> tuple[str, dict[str, Any], Validation, str]:
        """The catalog's workaround and plan when there is no valid draft (G27)."""
        note = f"{UNAVAILABLE} ({reason or 'unavailable'})"
        own = [p for p in context.knowledge.passages if p.ref == context.rule]
        if context.catalog_fix:
            draft = {
                "cause": next((p.content for p in own), context.summary),
                "steps": [context.catalog_fix],
                "risks": [],
                "recommended_actions": list(context.allowed),
                "confidence": None,
                "citations": [p.citation_id for p in own[:1]],
            }
            source = "catalog"
        else:
            draft = {
                "cause": f"No known fix for this incident. {context.summary}",
                "steps": [
                    "Look at the evidence lines and the component's recent loads.",
                ],
                "risks": [],
                "recommended_actions": [],
                "confidence": None,
                "citations": [],
            }
            source = "unavailable"
        checks = [{"check": "catalog", "ok": True, "detail": note}]
        return source, draft, Validation(checks=checks, error=None, thin_evidence=False), note

    @staticmethod
    def _row(
        context: SolutionContext,
        version: int,
        source: str,
        draft: dict[str, Any],
        validation: Validation,
        drafted: Drafted,
        latency_ms: int,
        *,
        rejected: bool = False,
        note: str | None = None,
        diagnose_timed_out: bool = False,
    ) -> IncidentSolution:
        return IncidentSolution(
            id=uuid.uuid4(),
            incident_id=context.incident_id,
            version=version,
            source=source,
            cause=draft["cause"],
            steps=list(draft["steps"]),
            risks=list(draft["risks"]),
            confidence=draft.get("confidence"),
            citations=_citations(draft, context),
            recommended_plan=_recommended(list(draft["recommended_actions"]), context),
            validation=[*validation.checks, *_screened(drafted.flagged)],
            thin_evidence=validation.thin_evidence,
            rejected=rejected,
            note=note,
            path=drafted.path,
            investigation=_investigation(draft, drafted) if source == "agent" else None,
            model=drafted.model if source == "agent" else None,
            latency_ms=latency_ms,
            scope=context.scope,
            diagnose_timed_out=diagnose_timed_out,
        )

    @staticmethod
    async def _record_run(
        session: AsyncSession,
        incident: Incident,
        drafted: Drafted,
        source: str,
        started_at: datetime,
        trigger: str,
    ) -> None:
        """The run in the agent registry's history, inputs and outputs as digests only."""
        agent = (
            await session.execute(select(Agent).where(Agent.key == DIAGNOSE_AGENT))
        ).scalar_one_or_none()
        if agent is None:
            return
        run = AgentRun(
            id=uuid.uuid4(),
            agent_id=agent.id,
            capability="draft_solution",
            product=incident.product,
            environment=incident.environment,
            incident_id=incident.id,
            workflow_id=solution_workflow_id(str(incident.id), trigger),
            trigger="incident_workflow",
            status="completed" if source == "agent" else "failed",
            outcome=(source if source == "agent" else (drafted.reason or source))[:32],
            started_at=started_at,
            ended_at=datetime.now(UTC),
        )
        session.add(run)
        await session.flush()
        reasons = iter(call["reason"] for call in drafted.calls)  # one per tool step, in order

        def reason_for(step_type: str) -> str | None:
            return next(reasons, None) if step_type.startswith("tool:") else None

        session.add_all(
            AgentStep(
                run_id=run.id,
                seq=n,
                step_type=step_type,
                output_digest=_digest(output) if output is not None else None,
                latency_ms=latency,
                rationale=_rationale(step_type, output, reason_for(step_type)),
            )
            for n, (step_type, latency, output) in enumerate(drafted.steps, start=1)
        )
