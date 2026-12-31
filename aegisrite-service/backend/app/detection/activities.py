"""DetectionWorkflow's activities (stories 08 and 12).

- `classify_candidate`: the Detect agent's step (story 12), as the environment's Detection
  mode says (app.services.detection_modes, set by an Admin).
  `off`, or paused through Governance like any agent: it reports why it didn't decide. Otherwise
  it runs the agent within its budget and records the run in `agent_runs` and `agent_steps`.
- `apply_decision`: acts on the agent's verdict in `live` mode, and on the fallback's
  (detection plan 7.4) whenever the agent didn't decide. In `shadow` mode the fallback acts and
  the agent's verdict is recorded beside it, for the shadow week (story 17). Incidents open
  through the same intake as every detection (IncidentService), so grouping, Suspected and
  redaction work exactly as for the API. A `noise` verdict dismisses the
  candidate, except an exact rule match, which opens as Suspected instead (G8). The decision
  and its DETECTION_DECIDED block (and CANDIDATE_DISMISSED) commit in one transaction.

Both are idempotent: the candidate's id is the detection's event id, so a retry after the
incident opened is a no-op for the incident workflow, and a decision already recorded is
returned as it is.
"""

import hashlib
import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import status
from opentelemetry import trace
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio import activity

from app.core.config import settings
from app.core.errors import AppError
from app.core.metrics import DETECTION_DECISION_SECONDS, DETECTION_DECISIONS, DETECTION_FALLBACK
from app.detection.agent import DetectionAgent, agent_plan
from app.detection.fallback import Plan, fallback_plan, probe_info, storm_summary, summary
from app.detection.types import AgentVerdict, CandidateRef, DecideRequest, DecisionResult
from app.knowledge.fallback import catalog_fix
from app.models.agent import Agent, AgentControl, AgentRun, AgentStep
from app.models.detection import DetectionCandidate, DetectionDecision
from app.repositories.audit_repo import AuditRepository
from app.repositories.product_repo import ProductRepository
from app.schemas.audit import AuditActor
from app.schemas.incident import DetectionEventIn, EvidenceIn
from app.schemas.signals import Candidate
from app.services.agent_runs import clean_rationale
from app.services.detection_modes import mode_of
from app.services.incident_service import IncidentService, IncidentStarter
from app.services.platform_rules import STORM, UNCLASSIFIED

logger = logging.getLogger(__name__)

DETECT_AGENT = "detect"
WORKFLOW_ACTOR = AuditActor.system("detection-workflow")
# Inside the 30 s activity: the rest is for gathering context and recording the run.
AGENT_HEADROOM_SECONDS = 5


async def detection_agent_paused(session: AsyncSession, product: str, environment: str) -> bool:
    return await agent_paused(session, DETECT_AGENT, product, environment)


async def agent_paused(
    session: AsyncSession, agent_key: str, product: str, environment: str
) -> bool:
    """Paused for this product environment, by the most specific control that applies."""
    agent = (
        await session.execute(select(Agent).where(Agent.key == agent_key))
    ).scalar_one_or_none()
    env = await ProductRepository(session).get_environment(product, environment)
    if agent is None or env is None:
        return False
    control = (
        await session.execute(
            select(AgentControl)
            .where(
                AgentControl.agent_id == agent.id,
                or_(AgentControl.product_id.is_(None), AgentControl.product_id == env.product_id),
                or_(AgentControl.environment_id.is_(None), AgentControl.environment_id == env.id),
            )
            .order_by(AgentControl.environment_id.is_(None), AgentControl.product_id.is_(None))
            .limit(1)
        )
    ).scalar_one_or_none()
    return bool(control and control.paused)


def _solution(candidate: Candidate, plan: Plan, verdict: AgentVerdict | None) -> dict[str, Any]:
    """What to do about it, shown on the incident (G18, G19)."""
    if verdict is not None and verdict.solution:
        return {
            "summary": verdict.solution,
            "source": verdict.solution_source or "agent",
            "citations": verdict.citations,
        }
    fix = catalog_fix(candidate.product, plan.rule_code) if plan.rule_code else None
    if fix:
        return {"summary": fix, "source": "catalog", "citations": [plan.rule_code]}
    return {
        "summary": "No known fix: look at the evidence lines and the component's recent loads.",
        "source": "none",
        "citations": [],
    }


def detection_event(
    candidate: Candidate, plan: Plan, reason: str, verdict: AgentVerdict | None = None
) -> DetectionEventIn:
    """The detection the intake receives. `verdict` is the agent's, when it decided."""
    if plan.rule_code is None or plan.entity is None:
        raise RuntimeError("a detection needs a rule code and an entity")
    pack: dict[str, Any] = {"solution": _solution(candidate, plan, verdict)}
    probe = probe_info(candidate)
    if probe is not None and plan.rule_code == UNCLASSIFIED:
        pack["probe"] = probe
    if verdict is not None:
        pack["decision"] = {
            "model": verdict.model,
            "evidence_ids": verdict.evidence_ids,
            "knowledge_note": verdict.knowledge_note,
            # Lines that read like instructions to a model: shown, never followed.
            "flagged_lines": verdict.flagged_lines,
        }
        reasoning = verdict.reasoning or plan.reason
    else:
        reasoning = f"Decided by the fallback because the Detect agent is {reason}: {plan.reason}."
    return DetectionEventIn(
        event_id=candidate.id,
        rule_id=plan.rule_code,
        product=candidate.product,
        environment=candidate.environment,
        entity=plan.entity,
        summary=summary(candidate, plan),
        occurred_at=candidate.first_seen,
        diagnostic_pack=pack,
        evidence=[
            EvidenceIn(
                time=line.time,
                line=line.line,
                level=line.level,
                component=line.component,
                request_id=line.request_id,
                signal_id=line.signal_id,
            )
            for line in candidate.evidence
        ],
        classification=plan.classification,
        decided_by="agent" if verdict is not None else "fallback",
        confidence=verdict.confidence if verdict is not None else None,
        reasoning=reasoning,
        priority=plan.priority,  # type: ignore[arg-type]
        candidate_ids=[candidate.id],
        suspected=plan.suspected,
    )


async def _open_storm_summary(
    intake: IncidentService,
    candidate: Candidate,
    storm: Plan,
    reason: str,
    decided: AgentVerdict | None,
) -> None:
    """Open (or join) the product's U02 summary beside the error's own U01, with its own event
    id so a redelivery is recognised. A summary refused never stops the U01."""
    event = detection_event(candidate, storm, reason, decided)
    try:
        await intake.accept_detection(
            event.model_copy(update={"event_id": f"{candidate.id}-storm"}), WORKFLOW_ACTOR
        )
    except AppError as exc:
        if exc.status_code >= status.HTTP_500_INTERNAL_SERVER_ERROR:
            raise  # Core unreachable: the activity is retried
        logger.warning("The storm summary for %s was refused: %s", candidate.id, exc.code)


async def recent_anomalies(session: AsyncSession, product: str, *, minutes: int) -> int:
    """Unclassified anomalies (U01 or U02) opened on the product within the storm window."""
    since = datetime.now(UTC) - timedelta(minutes=minutes)
    count = (
        await session.execute(
            select(func.count())
            .select_from(DetectionDecision)
            .where(
                DetectionDecision.product == product,
                DetectionDecision.shadow.is_(False),
                DetectionDecision.rule_code.in_((UNCLASSIFIED, STORM)),
                DetectionDecision.outcome == "new_anomaly",
                DetectionDecision.decided_at >= since,
            )
        )
    ).scalar_one()
    return int(count)


def _outcome(plan: Plan) -> str:
    if plan.action == "dismiss":
        return "noise"
    if plan.action == "pending":
        return "pending"
    return plan.classification or "known_fault"


def _digest(value: Any) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _rationale(step: Any) -> str | None:
    """The model's reasoning behind a model_decision step (each attempt keeps its own), cleaned
    for storage; none for the other steps."""
    if step.step_type == "model_decision" and isinstance(step.output, dict):
        reasoning = step.output.get("reasoning")
        return clean_rationale(reasoning if isinstance(reasoning, str) else None)
    return None


def _trace_id() -> str | None:
    context = trace.get_current_span().get_span_context()
    return format(context.trace_id, "032x") if context.is_valid else None


class DetectionActivities:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        starter: IncidentStarter | None = None,
        *,
        agent: DetectionAgent | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.starter = starter
        self._agent = agent

    @property
    def agent(self) -> DetectionAgent:
        if self._agent is None:
            self._agent = DetectionAgent(
                self.session_factory, threshold=settings.suspected_confidence_below
            )
        return self._agent

    @activity.defn(name="classify_candidate")
    async def classify_candidate(self, ref: CandidateRef) -> AgentVerdict:
        async with self.session_factory() as session:
            if await mode_of(session, ref.product, ref.environment) == "off":
                return AgentVerdict(available=False, reason="not deployed")
            if await detection_agent_paused(session, ref.product, ref.environment):
                return AgentVerdict(available=False, reason="paused")
            row = await session.get(DetectionCandidate, ref.candidate_id)
        if row is None:
            return AgentVerdict(available=False, reason="candidate not found")
        candidate = Candidate.model_validate(row.body)

        started = datetime.now(UTC)
        budget = max(settings.detection_agent_timeout_seconds - AGENT_HEADROOM_SECONDS, 1)
        run = await self.agent.decide(candidate, budget_seconds=budget)
        await self._record_run(candidate, row.workflow_id, run.verdict, run.steps, started)
        return run.verdict

    async def _record_run(
        self,
        candidate: Candidate,
        workflow_id: str,
        verdict: AgentVerdict,
        steps: list[Any],
        started: datetime,
    ) -> None:
        """The run in the agent registry's history, inputs and outputs as digests only."""
        async with self.session_factory() as session:
            agent = (
                await session.execute(select(Agent).where(Agent.key == DETECT_AGENT))
            ).scalar_one_or_none()
            if agent is None:
                return
            run = AgentRun(
                id=uuid.uuid4(),
                agent_id=agent.id,
                capability="classify_candidate",
                product=candidate.product,
                environment=candidate.environment,
                incident_id=None,
                workflow_id=workflow_id,
                trigger="detection_workflow",
                status="completed" if verdict.available else "failed",
                outcome=((verdict.outcome if verdict.available else verdict.reason) or "")[:32]
                or None,
                started_at=started,
                ended_at=datetime.now(UTC),
                trace_id=_trace_id(),
            )
            session.add(run)
            await session.flush()
            session.add_all(
                AgentStep(
                    run_id=run.id,
                    seq=n,
                    step_type=step.step_type,
                    input_digest=_digest(step.input) if step.input is not None else None,
                    output_digest=_digest(step.output) if step.output is not None else None,
                    latency_ms=step.latency_ms,
                    rationale=_rationale(step),
                )
                for n, step in enumerate(steps, start=1)
            )
            await session.commit()

    @activity.defn(name="apply_decision")
    async def apply_decision(self, request: DecideRequest) -> DecisionResult:
        ref, verdict = request.candidate, request.verdict
        async with self.session_factory() as session:
            mode = await mode_of(session, ref.product, ref.environment)
            done = (
                await session.execute(
                    select(DetectionDecision).where(
                        DetectionDecision.candidate_id == ref.candidate_id,
                        DetectionDecision.shadow.is_(False),
                    )
                )
            ).scalar_one_or_none()
            if done is not None:
                return DecisionResult(
                    done.outcome, done.decided_by, done.reasoning, done.incident_workflow_id
                )
            row = await session.get(DetectionCandidate, ref.candidate_id)
            if row is None:
                return DecisionResult("refused", "fallback", "candidate not found")
            candidate = Candidate.model_validate(row.body)

            by_agent = mode == "live" and verdict.available
            plan = (
                agent_plan(candidate, verdict)
                if by_agent
                else fallback_plan(candidate, persist_minutes=settings.anomaly_persist_minutes)
            )
            storm: Plan | None = None
            if plan.action == "open" and plan.rule_code == UNCLASSIFIED:
                recent = await recent_anomalies(
                    session, candidate.product, minutes=settings.anomaly_storm_minutes
                )
                storm = storm_summary(
                    plan, candidate.product, recent, storm_count=settings.anomaly_storm_count
                )
            decided_by = "agent" if by_agent else "fallback"
            outcome, new_status, workflow_id = _outcome(plan), "pending", None
            reason = (verdict.reasoning or plan.reason) if by_agent else plan.reason
            if plan.action == "open":
                intake = IncidentService(session, self.starter)
                decided = verdict if by_agent else None
                try:
                    event = detection_event(candidate, plan, verdict.reason, decided)
                    accepted = await intake.accept_detection(
                        event.model_copy(update={"storm": storm is not None}), WORKFLOW_ACTOR
                    )
                    if storm is not None:
                        await _open_storm_summary(intake, candidate, storm, verdict.reason, decided)
                except AppError as exc:
                    if exc.status_code >= status.HTTP_500_INTERNAL_SERVER_ERROR:
                        raise  # Core unreachable: the activity is retried
                    outcome, new_status = "refused", "refused"
                    reason = f"{exc.code}: {exc.message}"
                else:
                    new_status, workflow_id = "incident", accepted.workflow_id
            elif plan.action == "dismiss":
                new_status = "dismissed"

            now = datetime.now(UTC)
            # The column is a 32-bit integer: an older candidate must not overflow it.
            elapsed_ms = int((now - candidate.raised_at).total_seconds() * 1000)
            latency_ms = min(max(elapsed_ms, 0), 2**31 - 1)
            session.add(
                DetectionDecision(
                    candidate_id=candidate.id,
                    product=candidate.product,
                    environment=candidate.environment,
                    workflow_id=row.workflow_id,
                    decided_by=decided_by,
                    outcome=outcome,
                    rule_code=plan.rule_code,
                    entity=plan.entity,
                    priority=plan.priority,
                    confidence=verdict.confidence if by_agent else None,
                    reasoning=reason[:4000],
                    fallback_reason=None if by_agent else verdict.reason[:64],
                    incident_workflow_id=workflow_id,
                    latency_ms=latency_ms,
                    shadow=False,
                )
            )
            if verdict.available and mode in ("shadow", "live"):
                # The comparison (story 17): whichever side didn't act is recorded beside the
                # one that did, with shadow=true. In shadow mode that is the agent; in live mode
                # (the shadow week) the fallback.
                shadow_by = "agent" if mode == "shadow" else "fallback"
                would = (
                    agent_plan(candidate, verdict)
                    if shadow_by == "agent"
                    else fallback_plan(candidate, persist_minutes=settings.anomaly_persist_minutes)
                )
                session.add(
                    DetectionDecision(
                        candidate_id=candidate.id,
                        product=candidate.product,
                        environment=candidate.environment,
                        workflow_id=row.workflow_id,
                        decided_by=shadow_by,
                        outcome=_outcome(would),
                        rule_code=would.rule_code,
                        entity=would.entity,
                        priority=would.priority,
                        confidence=verdict.confidence if shadow_by == "agent" else None,
                        reasoning=(
                            (verdict.reasoning or would.reason)
                            if shadow_by == "agent"
                            else would.reason
                        )[:4000],
                        fallback_reason=None,
                        incident_workflow_id=None,
                        latency_ms=latency_ms,
                        shadow=True,
                    )
                )
            row.status = new_status
            audit = AuditRepository(session)
            await audit.append_block(
                "DETECTION_DECIDED",
                {
                    "candidate_id": candidate.id,
                    "kind": candidate.kind,
                    "rule_id": plan.rule_code or candidate.rule_code,
                    "entity": plan.entity or candidate.entity,
                    "outcome": outcome,
                    "decided_by": decided_by,
                    "confidence": verdict.confidence if by_agent else None,
                    "fallback_reason": None if by_agent else verdict.reason,
                    "incident_workflow_id": workflow_id,
                },
                actor=WORKFLOW_ACTOR,
                target_type="candidate",
                target_id=candidate.id,
                reason=reason[:500],
            )
            if plan.action == "dismiss":
                await audit.append_block(
                    "CANDIDATE_DISMISSED",
                    {
                        "candidate_id": candidate.id,
                        "kind": candidate.kind,
                        "component": candidate.component,
                        "entity": candidate.entity,
                        "confidence": verdict.confidence,
                    },
                    actor=WORKFLOW_ACTOR,
                    target_type="candidate",
                    target_id=candidate.id,
                    reason=reason[:500],
                )
            await session.commit()

        DETECTION_DECISIONS.labels(candidate.product, outcome, decided_by).inc()
        if not by_agent:
            DETECTION_FALLBACK.labels(verdict.reason).inc()
        DETECTION_DECISION_SECONDS.labels(decided_by).observe(latency_ms / 1000)
        return DecisionResult(outcome, decided_by, reason, workflow_id)
