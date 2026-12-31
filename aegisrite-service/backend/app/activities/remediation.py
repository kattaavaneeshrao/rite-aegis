"""The planning agent's proposal step (Phase 1, decision D11; plans from story 21, G22).

For each incident it proposes the rule's plan: its steps, with parameters filled from the
incident and its evidence (app/services/plans.py). It asks the decision gate about each step
and takes the strictest answer, so one approval covers the plan. It records the decision with
the plan, the agent run, the incident's new state, a timeline entry and an ACTION_DECIDED audit
block in one transaction.

Every plan waits for a person's approval unless an Admin made its environment Autonomous (the
user's call, 19-Oct). Before the gate is asked, its model says how sure it is, from 0 to 1, that
the plan fits this incident, and why (story R-01, app/remediation/fit.py), for the approver to
read. In Supervised the gate asks a person for every plan; in Autonomous an auto-tier plan runs
on its own, unless the model's confidence is below the bar: then it is decided at tier `approve`
and a person decides. The check never loosens a decision; without a model the plan is decided as
its tier and the mode say.

It never calls a product itself: only the executor does (app/executor), and a test checks
that. From Phase 2 it says whether the decision leads to approval or execution, which needs
the environment's `planning.execute` flag.
"""

import hashlib
import json
import logging
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from opentelemetry import trace
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio import activity

from app.ai.gateway import LLMGateway
from app.ai.models import ModelGateways
from app.ai.usage import incident_usage
from app.core.config import settings
from app.core.metrics import GATE_DECISIONS
from app.integrations.secrets import secret_box
from app.models.agent import Agent, AgentRun, AgentStep
from app.models.catalog import Action, Rule
from app.models.decision import ActionDecision
from app.models.incident import TERMINAL_STATES, Incident
from app.models.incident_event import IncidentEvent
from app.models.product import Environment
from app.models.solution import IncidentSolution
from app.remediation import planning
from app.remediation.fit import STUB_RESPONDERS as FIT_STUB_RESPONDERS
from app.remediation.fit import FitFacts, PlanFit, check_fit, evidence_lines
from app.remediation.planning import (
    ACTION_PLAN,
    CODE_CHANGE_NEEDED,
    MAX_ROUNDS,
    NO_PLAN,
    Planned,
    PlanningFacts,
    plan_with_model,
    skipped_reason,
    stricter_tier,
)
from app.repositories.audit_repo import AuditRepository
from app.repositories.catalog_repo import CatalogRepository
from app.repositories.incident_event_repo import IncidentTimeline
from app.schemas.audit import AuditActor
from app.schemas.gate import Decision, DecisionInput
from app.services.agent_runs import clean_rationale
from app.services.decision_gate import DecisionGate, hold
from app.services.feature_flags import PLANNING_EXECUTE, PLANNING_PROPOSE, is_enabled
from app.services.gate_input import build_gate_input, controls_for, read_killswitch
from app.services.plans import (
    PlanError,
    PlanStep,
    check_parameters,
    combine,
    describe,
    plan_is_rule_bound,
    plan_templates,
    resolve_plan,
)
from app.workflows import lifecycle
from app.workflows.types import PlanningStopRequest, ProposeRequest, ProposeResult

logger = logging.getLogger(__name__)

PLANNING_AGENT = "planning"
# A plan a person asks for is always someone else's to approve (G30), whatever the fault's tier.
REQUESTED_TIER = "approve"
# A plan the agent's model doubts fits the incident (R-01): a person decides, even in Autonomous.
DOUBTFUL_TIER = "approve"
PLANNING_ACTOR = AuditActor.system("aegis-planning")
NOT_RECORDED = ProposeResult(recorded=False, outcome="", check=0, reason="", wait=None)
# The model's stand-in answers, for tests and the demo.
STUB_RESPONDERS = {**FIT_STUB_RESPONDERS, **planning.STUB_RESPONDERS}
MAX_EARLIER_ROUNDS = 6


@dataclass(frozen=True)
class PlanRecord:
    """What the proposal's decision records beyond the gate's answer (Aegis v2 B4)."""

    kind: str = ACTION_PLAN
    code_change: str | None = None
    no_plan_reason: str | None = None
    tier: str | None = None
    round: int = 1
    instruction: str | None = None
    # Planning's own answer (workflow.patched "planning-v2"): its timeline entries are written.
    v2: bool = False


def _digest(value: Any) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _result(decision: ActionDecision, *, may_execute: bool) -> ProposeResult:
    may_act = may_execute and decision.action_code is not None
    kind = decision.plan_kind or ACTION_PLAN
    wait = lifecycle.wait_for(decision.outcome, decision.reason)
    if kind == CODE_CHANGE_NEEDED or (kind == NO_PLAN and decision.round > 1):
        # People answer: a code change is theirs to make, and a re-plan with nothing to offer
        # has to go back to the person who asked for it.
        wait = lifecycle.WAIT_PEOPLE
    return ProposeResult(
        recorded=True,
        outcome=decision.outcome,
        check=decision.check_no,
        reason=decision.reason,
        wait=wait,
        next_step=lifecycle.next_step_for(decision.outcome, decision.check_no, may_execute=may_act),
        plan_kind=kind,
    )


async def _may_execute(session: AsyncSession, incident: Incident) -> bool:
    return await is_enabled(
        session,
        PLANNING_EXECUTE,
        product_id=incident.product_id,
        environment_id=incident.environment_id,
    )


async def _explanation(session: AsyncSession, incident_id: uuid.UUID) -> str | None:
    """The incident's latest solution's cause, if one is written."""
    cause: str | None = await session.scalar(
        select(IncidentSolution.cause)
        .where(IncidentSolution.incident_id == incident_id, IncidentSolution.rejected.is_(False))
        .order_by(IncidentSolution.version.desc())
        .limit(1)
    )
    return cause


def _incident_facts(incident: Incident, rule: Rule | None) -> dict[str, Any]:
    return {
        "rule": incident.rule_id,
        "fault": {"name": rule.name, "looks_like": rule.signature} if rule else None,
        "title": incident.title,
        "summary": incident.summary,
        "entity": incident.entity,
        "environment": incident.environment,
        "priority": incident.priority,
        "tier": incident.tier,
        "seen": incident.detection_count,
        "first_seen": incident.first_seen_at,
        "last_seen": incident.last_seen_at,
        "classification": incident.classification,
        "confidence": incident.confidence,
    }


def _fit_facts(
    incident: Incident,
    rule: Rule | None,
    steps: list[PlanStep],
    actions: list[Action],
    explanation: str | None,
) -> FitFacts:
    """What the model reads to judge the plan (R-01): never the gate's input or a secret."""
    return FitFacts(
        product=incident.product,
        rule=f"{incident.rule_id} ({rule.name})" if rule is not None else incident.rule_id,
        incident=_incident_facts(incident, rule),
        plan=[
            {
                **describe(step, action),
                "does": action.description,
                "precondition": action.precondition,
                "verified_by": action.verification,
            }
            for step, action in zip(steps, actions, strict=True)
        ],
        evidence=evidence_lines(incident.diagnostic_pack),
        explanation=explanation,
    )


class RemediationActivities:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        gate: DecisionGate,
        *,
        llm: LLMGateway | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.gate = gate
        self._llm = llm
        # Read through this activity's own sessions, not the process's engine.
        self._models = ModelGateways(session_factory, secret_box)

    async def _gateway(self) -> LLMGateway:
        """The model an Admin linked to the Planning agent, read again as it changes (M-05)."""
        if self._llm is not None:
            return self._llm
        return await self._models.for_agent(PLANNING_AGENT, responders=STUB_RESPONDERS)

    @activity.defn(name="propose_action")
    async def propose_action(self, request: ProposeRequest) -> ProposeResult:
        incident_id = uuid.UUID(request.incident_id)
        started_at = datetime.now(UTC)

        async with self.session_factory() as session:
            existing = await self._decision(session, incident_id, request.decision_seq)
            incident = await session.get(Incident, incident_id)
            if existing is not None and incident is not None:
                return _result(existing, may_execute=await _may_execute(session, incident))
            if incident is None or incident.status in TERMINAL_STATES:
                return NOT_RECORDED
            if not await is_enabled(
                session,
                PLANNING_PROPOSE,
                product_id=incident.product_id,
                environment_id=incident.environment_id,
            ):
                return NOT_RECORDED
            may_execute = await _may_execute(session, incident)
            agent = (
                await session.execute(select(Agent).where(Agent.key == PLANNING_AGENT))
            ).scalar_one()
            environment = await session.get(Environment, incident.environment_id)
            catalog = CatalogRepository(session)
            rule = await catalog.get_rule(incident.product_id, incident.rule_id)
            steps: list[PlanStep] = []
            actions: list[Action] = []
            problem: PlanError | None = None
            requested = request.solution_version is not None
            v2 = request.planning_v2 and not requested
            replan = request.instruction is not None
            if requested or (rule is not None and plan_templates(rule)):
                try:
                    steps = (
                        await self._requested_plan(session, incident_id, request)
                        if requested
                        else resolve_plan(rule, incident)  # type: ignore[arg-type]
                    )
                    for step in steps:
                        found = await catalog.get_action(incident.product_id, step.code)
                        if found is None:
                            raise PlanError("no_mapped_action", f"{step.code} isn't in the catalog")
                        check_parameters(step, found)
                        actions.append(found)
                except PlanError as exc:
                    logger.warning("Incident %s: its plan can't be proposed: %s", incident_id, exc)
                    problem, actions = exc, []
            facts = (
                _fit_facts(incident, rule, steps, actions, await _explanation(session, incident_id))
                if actions and not v2
                else None
            )
            rule_steps = list(steps) if actions else None
            planning_facts = (
                await self._planning_facts(
                    session, incident, rule, request, rule_steps, actions, agent
                )
                if v2
                else None
            )
            incident_tier = incident.tier
            environment_id = environment.id if environment is not None else None

        # Outside any transaction: the model may take a few seconds.
        fit: PlanFit | None = None
        planned: Planned | None = None
        if planning_facts is not None:
            with incident_usage(incident_id):
                planned = await plan_with_model(
                    await self._gateway(),
                    planning_facts,
                    budget_seconds=planning.planning_budget(),
                )
        elif facts is not None:
            with incident_usage(incident_id):
                fit = await check_fit(
                    await self._gateway(), facts, budget_seconds=settings.remediation_fit_seconds
                )
        kind = ACTION_PLAN if actions else NO_PLAN
        code_change: str | None = None
        no_plan_reason: str | None = None
        model_tier: str | None = None
        fault_plan = False  # the answer is the known fault's own plan, unchanged
        if planned is not None:
            if planned.skipped is not None:
                fit = PlanFit(checked=False, skipped=planned.skipped)
                fault_plan = rule_steps is not None
                if not actions and not replan:
                    # No starting plan to fall back on: say why there is no plan, never blank.
                    no_plan_reason = skipped_reason(planned.skipped, planning.planning_budget())
                if replan:
                    # Nothing to honour the instruction with: back to the people.
                    kind, steps, actions, problem, fault_plan = NO_PLAN, [], [], None, False
                    no_plan_reason = (
                        f"Planning's model could not plan again ({planned.skipped}); "
                        "people decide what next"
                    )
            else:
                fit, model_tier = planned.fit, planned.tier
                if planned.kind is None:
                    raise RuntimeError("a plan without a problem must name its kind")
                kind, problem = planned.kind, None
                code_change, no_plan_reason = planned.code_change, planned.no_plan_reason
                steps, actions = planned.steps, planned.actions
                # The fault's own plan means the rule's actions and targets as the incident
                # fills them (checked afresh, not from the model's answer); anything else
                # needs a person.
                fault_plan = planned.same_as(rule_steps) and (
                    requested or plan_is_rule_bound(rule, incident, planned.steps)
                )
        tier = REQUESTED_TIER if (requested or replan) else None
        if planned is not None and planned.skipped is None and kind == ACTION_PLAN:
            # The model can only tighten: a plan that is the fault's own keeps the fault's tier;
            # any other plan is at least `approve`. (A new anomaly's tier, `investigate`, is the
            # platform's and would never allow a plan.)
            tier = stricter_tier(tier, model_tier, incident_tier if fault_plan else "approve")
        if fit is not None and fit.doubtful and (tier or incident_tier) == "auto":
            tier = DOUBTFUL_TIER

        inputs: list[DecisionInput | None] = [None] * len(actions)
        if environment_id is not None and actions:
            async with self.session_factory() as session:
                incident = await session.get(Incident, incident_id)
                environment = await session.get(Environment, environment_id)
                agent = (
                    await session.execute(select(Agent).where(Agent.key == PLANNING_AGENT))
                ).scalar_one()
                killswitch = await read_killswitch(self.session_factory)
                for n, action in enumerate(actions):
                    if incident is None or environment is None:
                        break
                    try:
                        inputs[n] = await build_gate_input(
                            session,
                            agent=agent,
                            incident=incident,
                            environment=environment,
                            action=action,
                            killswitch=killswitch,
                            now=started_at,
                            tier=tier,
                        )
                    except ValidationError:
                        logger.exception("Gate input for incident %s is invalid", incident_id)

        fit_ms = fit.latency_ms if fit is not None else 0
        input_ms = int((datetime.now(UTC) - started_at).total_seconds() * 1000) - fit_ms
        gate_started = time.perf_counter()
        if kind != ACTION_PLAN and (planned is not None and (planned.skipped is None or replan)):
            # Planning's answer is a code change or no plan: nothing for the gate to decide.
            decisions = [Decision(outcome="NO_ACTION", check=0, reason=kind)]
        elif problem is not None:
            decisions = [Decision(outcome="NO_ACTION", check=0, reason=problem.reason)]
        elif not actions:
            decisions = [await self._decide(None, None)]
        else:
            decisions = [
                await self._decide(action, gate_input)
                for action, gate_input in zip(actions, inputs, strict=True)
            ]
        gate_ms = int((time.perf_counter() - gate_started) * 1000)
        plan = [
            {
                **describe(step, action),
                "outcome": decided.outcome,
                "check": decided.check,
                "reason": decided.reason,
                "would_be": decided.would_be.model_dump() if decided.would_be else None,
            }
            for step, action, decided in zip(steps, actions, decisions, strict=False)
        ]
        return await self._record(
            incident_id,
            request.decision_seq,
            agent_key=PLANNING_AGENT,
            action=actions[0] if actions else None,
            gate_input=inputs[0] if inputs else None,
            decision=combine(decisions),
            started_at=started_at,
            timings=(input_ms, gate_ms),
            may_execute=may_execute,
            plan=plan or None,
            note=str(problem) if problem else None,
            request=request,
            fit=fit,
            record=PlanRecord(
                kind=kind,
                code_change=clean_rationale(code_change) if code_change else None,
                no_plan_reason=clean_rationale(no_plan_reason) if no_plan_reason else None,
                tier=(tier or incident_tier) if kind == ACTION_PLAN else model_tier,
                round=request.round,
                instruction=request.instruction,
                v2=v2,
            ),
        )

    @activity.defn(name="planning_rounds_exhausted")
    async def planning_rounds_exhausted(self, request: PlanningStopRequest) -> None:
        """Planning has used its rounds: say so on the timeline. People decide what next."""
        incident_id = uuid.UUID(request.incident_id)
        async with self.session_factory() as session:
            timeline = IncidentTimeline(session)
            incident = await timeline.lock(incident_id)
            if incident is None or incident.status in TERMINAL_STATES:
                return
            already = await session.scalar(
                select(IncidentEvent.id).where(
                    IncidentEvent.incident_id == incident_id,
                    IncidentEvent.type == "PLANNING_ROUNDS_EXHAUSTED",
                    IncidentEvent.data["round"].as_integer() == request.round,
                    IncidentEvent.data["instruction"].as_string() == request.instruction,
                )
            )
            if already is not None:
                return
            data = {
                "round": request.round,
                "max_rounds": MAX_ROUNDS,
                "instruction": request.instruction,
                "reason": f"Planning stopped after {request.round} rounds; people decide what next",
            }
            actor = AuditActor.user(request.actor) if "@" in request.actor else PLANNING_ACTOR
            await timeline.append(incident_id, "PLANNING_ROUNDS_EXHAUSTED", actor=actor, data=data)
            await AuditRepository(session).append_block(
                "PLANNING_ROUNDS_EXHAUSTED",
                data,
                actor=PLANNING_ACTOR,
                target_type="incident",
                target_id=str(incident_id),
                reason=str(data["reason"]),
            )
            await session.commit()

    async def _planning_facts(
        self,
        session: AsyncSession,
        incident: Incident,
        rule: Rule | None,
        request: ProposeRequest,
        rule_steps: list[PlanStep] | None,
        rule_actions: list[Action],
        agent: Agent,
    ) -> PlanningFacts:
        """What Planning's one call reads: the incident, the fault's plan (the starting point),
        the actions it may choose from, the diagnosis, the earlier rounds and the instruction."""
        catalog = CatalogRepository(session)
        controls = await controls_for(session, agent, incident)
        allowed = set(controls[0][0].allow_list) if controls else set()
        in_plan = {a.code for a in rule_actions}
        offered = [
            a
            for a in await catalog.list_actions(incident.product)
            if a.enabled and (a.code in allowed or a.code in in_plan)
        ]
        solution = (
            await session.execute(
                select(IncidentSolution)
                .where(
                    IncidentSolution.incident_id == incident.id,
                    IncidentSolution.rejected.is_(False),
                )
                .order_by(IncidentSolution.version.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        earlier = (
            await session.execute(
                select(ActionDecision)
                .where(
                    ActionDecision.incident_id == incident.id,
                    ActionDecision.phase == "proposal",
                    ActionDecision.decision_seq < request.decision_seq,
                )
                .order_by(ActionDecision.decision_seq.desc())
                .limit(MAX_EARLIER_ROUNDS)
            )
        ).scalars()
        rounds = [
            {
                "round": row.round,
                "kind": row.plan_kind,
                "plan": [
                    {"code": step.get("code"), "parameters": step.get("parameters")}
                    for step in row.plan or []
                ],
                "code_change": row.code_change,
                "no_plan_reason": row.no_plan_reason,
                "instruction": row.instruction,
            }
            for row in earlier
        ]
        rounds.reverse()
        return PlanningFacts(
            product=incident.product,
            incident=_incident_facts(incident, rule),
            evidence=evidence_lines(incident.diagnostic_pack),
            starting_plan=(
                [
                    {**describe(step, action), "does": action.description}
                    for step, action in zip(rule_steps, rule_actions, strict=True)
                ]
                if rule_steps and rule_actions
                else None
            ),
            rule=f"{incident.rule_id} ({rule.name})" if rule is not None else incident.rule_id,
            catalog=offered,
            explanation=solution.cause if solution else None,
            # B3 adds a scope to the solution record; older solutions have none.
            scope=getattr(solution, "scope", None) if solution else None,
            earlier_rounds=rounds,
            instruction=request.instruction,
            starting_steps=rule_steps,
        )

    @staticmethod
    async def _requested_plan(
        session: AsyncSession, incident_id: uuid.UUID, request: ProposeRequest
    ) -> list[PlanStep]:
        """The steps of the solution version a person asked for, as it recommended them."""
        solution = (
            await session.execute(
                select(IncidentSolution).where(
                    IncidentSolution.incident_id == incident_id,
                    IncidentSolution.version == request.solution_version,
                    IncidentSolution.rejected.is_(False),
                )
            )
        ).scalar_one_or_none()
        if solution is None or not solution.recommended_plan:
            raise PlanError(
                "no_recommended_plan",
                f"solution version {request.solution_version} recommends no action",
            )
        return [
            PlanStep(str(step["code"]), {k: str(v) for k, v in step["parameters"].items()})
            for step in solution.recommended_plan
        ]

    async def _decide(self, action: Action | None, gate_input: DecisionInput | None) -> Decision:
        if action is None:
            # The rule maps to no action, so there is nothing to propose.
            return Decision(outcome="NO_ACTION", check=0, reason="no_mapped_action")
        if gate_input is None:
            return hold("invalid_input")
        return await self.gate.decide(gate_input)

    async def _record(
        self,
        incident_id: uuid.UUID,
        decision_seq: int,
        *,
        agent_key: str,
        action: Action | None,
        gate_input: DecisionInput | None,
        decision: Decision,
        started_at: datetime,
        timings: tuple[int, int],
        may_execute: bool,
        plan: list[dict[str, Any]] | None = None,
        note: str | None = None,
        request: ProposeRequest | None = None,
        fit: PlanFit | None = None,
        record: PlanRecord | None = None,
    ) -> ProposeResult:
        record = record or PlanRecord(kind=ACTION_PLAN if plan else NO_PLAN)
        input_doc = gate_input.model_dump(mode="json") if gate_input else None
        input_digest = _digest(input_doc) if input_doc is not None else None
        would_be = decision.would_be
        record_started = time.perf_counter()

        async with self.session_factory() as session:
            timeline = IncidentTimeline(session)
            incident = await timeline.lock(incident_id)
            if incident is None or incident.status in TERMINAL_STATES:
                return NOT_RECORDED
            # A concurrent attempt of this activity may have recorded it meanwhile.
            existing = await self._decision(session, incident_id, decision_seq)
            if existing is not None:
                return _result(existing, may_execute=may_execute)

            row = ActionDecision(
                id=uuid.uuid4(),
                incident_id=incident_id,
                decision_seq=decision_seq,
                agent_key=agent_key,
                action_code=action.code if action else None,
                entity=incident.entity,
                phase="proposal",
                outcome=decision.outcome,
                check_no=decision.check,
                reason=decision.reason,
                would_be_outcome=would_be.outcome if would_be else None,
                would_be_check=would_be.check if would_be else None,
                would_be_reason=would_be.reason if would_be else None,
                policy_version=decision.policy_version,
                input=input_doc,
                input_digest=input_digest,
                evaluated_at=started_at,
                latency_ms=timings[1],
                plan=plan,
                fit=fit.to_dict() if fit is not None else None,
                requested_by=request.requested_by if request else None,
                solution_version=request.solution_version if request else None,
                plan_kind=record.kind,
                code_change=record.code_change,
                no_plan_reason=record.no_plan_reason,
                fit_score=fit.confidence if fit is not None and fit.checked else None,
                tier=record.tier,
                round=record.round,
                instruction=record.instruction,
            )
            session.add(row)
            if request is not None and request.requested_by and request.caused_by != "confirmed":
                # A person asked for this proposal (a solution's plan, or another proposal).
                asker = (
                    AuditActor.user(request.requested_by)
                    if request.requested_by_type == "user"
                    else AuditActor.system(request.requested_by)
                )
                asked = {
                    "caused_by": request.caused_by,
                    "solution_version": request.solution_version,
                    "plan": [step["code"] for step in plan or []],
                    "decision_id": str(row.id),
                }
                asked_event = "PLAN_REQUESTED"
                if request.caused_by == "replan" and record.v2:
                    # A person rejected the previous plan with an instruction: round N.
                    asked_event = "REPLAN_REQUESTED"
                    asked |= {"round": record.round, "instruction": record.instruction}
                await timeline.append(incident_id, asked_event, actor=asker, data=asked)
                await AuditRepository(session).append_block(
                    asked_event,
                    asked,
                    actor=asker,
                    target_type="incident",
                    target_id=str(incident_id),
                    reason=request.reason,
                )

            previous_state = incident.status
            down = lifecycle.is_component_down(incident.diagnostic_pack)
            incident.status = lifecycle.incident_state_for(decision.outcome, component_down=down)
            if record.kind == CODE_CHANGE_NEEDED:
                # Waits for people, who make the change (there is no code-fix route yet).
                incident.status = "AWAITING_CODE_FIX"
            incident.outcome = lifecycle.incident_outcome_for(
                decision.outcome, would_be.outcome if would_be else None
            )
            summary: dict[str, Any] = {
                "decision_id": str(row.id),
                "action_code": row.action_code,
                "outcome": decision.outcome,
                "check": decision.check,
                "reason": decision.reason,
                "would_be": would_be.model_dump() if would_be else None,
                "policy_version": decision.policy_version,
                "input_digest": input_digest,
            }
            if down:
                summary["component_down"] = True
            if row.requested_by:
                summary["requested_by"] = row.requested_by
                summary["solution_version"] = row.solution_version
            if plan:
                summary["plan"] = [
                    {k: step[k] for k in ("code", "preview", "outcome", "check", "reason")}
                    for step in plan
                ]
            if note:
                summary["note"] = note
            if fit is not None:
                summary["fit"] = fit.to_dict()
            await timeline.append(
                incident_id, "DECISION_RECORDED", actor=PLANNING_ACTOR, data=summary
            )
            audit = AuditRepository(session)
            await audit.append_block(
                "ACTION_DECIDED",
                summary,
                actor=PLANNING_ACTOR,
                target_type="incident",
                target_id=str(incident_id),
                reason=decision.reason,
            )
            if record.v2:
                await self._planning_entries(timeline, audit, incident_id, row, record, plan, fit)
            if incident.status == "HELD" and previous_state != "HELD":
                await timeline.append(
                    incident_id, "HELD", actor=PLANNING_ACTOR, data={"reason": decision.reason}
                )
                await audit.append_block(
                    "INCIDENT_HELD",
                    {"decision_id": str(row.id)},
                    actor=PLANNING_ACTOR,
                    target_type="incident",
                    target_id=str(incident_id),
                    reason=decision.reason,
                )
            elif previous_state == "HELD" and incident.status != "HELD":
                await timeline.append(
                    incident_id,
                    "RELEASED",
                    actor=PLANNING_ACTOR,
                    data={"decision_id": str(row.id)},
                )
                await audit.append_block(
                    "INCIDENT_RELEASED",
                    {"decision_id": str(row.id)},
                    actor=PLANNING_ACTOR,
                    target_type="incident",
                    target_id=str(incident_id),
                    reason=f"Re-evaluated: {decision.outcome}",
                )

            agent = (
                await session.execute(select(Agent).where(Agent.key == agent_key))
            ).scalar_one()
            run = AgentRun(
                id=uuid.uuid4(),
                agent_id=agent.id,
                capability="propose_action",
                product=incident.product,
                environment=incident.environment,
                incident_id=incident_id,
                workflow_id=incident.workflow_id,
                trigger="incident_workflow",
                status="completed",
                outcome=decision.outcome,
                started_at=started_at,
                ended_at=datetime.now(UTC),
                trace_id=_trace_id(),
            )
            session.add(run)
            await session.flush()
            input_ms, gate_ms = timings
            steps = [
                AgentStep(
                    run_id=run.id,
                    step_type="build_input",
                    output_digest=input_digest,
                    latency_ms=input_ms,
                )
            ]
            if fit is not None:
                steps.append(
                    AgentStep(
                        run_id=run.id,
                        step_type="plan_fit",
                        output_digest=_digest(fit.to_dict()),
                        latency_ms=fit.latency_ms,
                        rationale=clean_rationale(fit.reasoning),
                    )
                )
            steps += [
                AgentStep(
                    run_id=run.id,
                    step_type="policy_decision",
                    input_digest=input_digest,
                    output_digest=_digest(decision.model_dump()),
                    latency_ms=gate_ms,
                    policy_outcome=decision.outcome,
                ),
                AgentStep(
                    run_id=run.id,
                    step_type="record",
                    latency_ms=int((time.perf_counter() - record_started) * 1000),
                ),
            ]
            for seq, step in enumerate(steps, start=1):
                step.seq = seq
            session.add_all(steps)
            await session.commit()

        GATE_DECISIONS.labels(
            incident.product, incident.environment, decision.outcome, str(decision.check)
        ).inc()
        return _result(row, may_execute=may_execute)

    @staticmethod
    async def _planning_entries(
        timeline: IncidentTimeline,
        audit: AuditRepository,
        incident_id: uuid.UUID,
        row: ActionDecision,
        record: PlanRecord,
        plan: list[dict[str, Any]] | None,
        fit: PlanFit | None,
    ) -> None:
        """The timeline entry for what Planning answered (Aegis v2 B4), and for the code change
        and no-plan answers the audit ledger entry that people are asked to look at."""
        data: dict[str, Any] = {
            "decision_id": str(row.id),
            "round": record.round,
            "fit_score": row.fit_score,
            "tier": record.tier,
        }
        if record.kind == ACTION_PLAN:
            data["plan"] = [
                {k: step[k] for k in ("code", "preview", "outcome", "check", "reason")}
                for step in plan or []
            ]
            await timeline.append(incident_id, "PLAN_PROPOSED", actor=PLANNING_ACTOR, data=data)
            return
        if record.kind == CODE_CHANGE_NEEDED:
            event, text = "CODE_CHANGE_NEEDED", record.code_change or ""
            data |= {"code_change": text, "reason": text}
        else:
            event, text = "NO_PLAN", record.no_plan_reason or ""
            data["reason"] = text
        if fit is not None and fit.checked:
            data["concerns"] = fit.concerns
        await timeline.append(incident_id, event, actor=PLANNING_ACTOR, data=data)
        await audit.append_block(
            event,
            data,
            actor=PLANNING_ACTOR,
            target_type="incident",
            target_id=str(incident_id),
            reason=text[:500] or event,
        )

    @staticmethod
    async def _decision(
        session: AsyncSession, incident_id: uuid.UUID, decision_seq: int
    ) -> ActionDecision | None:
        stmt = select(ActionDecision).where(
            ActionDecision.incident_id == incident_id,
            ActionDecision.phase == "proposal",
            ActionDecision.decision_seq == decision_seq,
        )
        return (await session.execute(stmt)).scalar_one_or_none()


def _trace_id() -> str | None:
    context = trace.get_current_span().get_span_context()
    return format(context.trace_id, "032x") if context.is_valid else None
