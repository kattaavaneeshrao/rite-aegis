"""The executor's activities, run under the planning agent's identity (TRD 6.3, 6.4, 15.5).

- `prepare_action` takes the entity lock (decision E11) for one step of the proposal's plan
  (story 21, G22), checks the precondition live and, when a person must approve, opens one
  approval for the whole plan, with every step's exact call (BR-APR-01). A later step runs
  under that approval.
- `execute_action` is the last check and the call, in one step: it asks the gate again with
  live state and the approval, re-checks the precondition (BR-APR-04), reads the kill switch
  once more, then signs a single-use token and calls the product. Anything but RUN means no
  call (TRD 6.4, BR-GOV-01).
- `poll_execution` asks the product how the execution is going.
- `finish_action` records how the attempt ended and releases the entity.

Errors Core can get past by trying again (the product unreachable, a 5xx or 429) are raised as
retryable; every retry re-runs the gate and sends the same Idempotency-Key, so nothing runs
twice (TRD 6.9). A retry that finds a call may already have reached the product, but the gate
now refuses, fails the action for people to check rather than calling again.
"""

import hashlib
import json
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from jsonschema import Draft202012Validator
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio import activity
from temporalio.exceptions import ApplicationError

from app.activities.remediation import PLANNING_ACTOR, PLANNING_AGENT, REQUESTED_TIER
from app.core.config import settings
from app.core.database import async_session_factory
from app.core.metrics import (
    ACTION_REFUSALS,
    ACTIONS,
    APPROVAL_TO_CALL,
    APPROVALS,
    KILLSWITCH_REFUSALS,
)
from app.core.redaction import redact_sensitive_data
from app.executor.endpoints import ActionEndpoint, EndpointLookup, MapEndpoints
from app.executor.product_client import ProductClient, ProductRefusedError, ProductUnavailableError
from app.executor.signing import Signer, SigningUnavailableError, action_token, load_signer
from app.integrations.boxes import affected_boxes, evidence_component
from app.integrations.maps import latest
from app.integrations.secrets import secret_box
from app.models.action_run import LIVE_STATUSES, ActionRun
from app.models.agent import Agent
from app.models.approval import Approval
from app.models.catalog import Action
from app.models.decision import ActionDecision
from app.models.incident import TERMINAL_STATES, Incident
from app.models.incident_event import IncidentEvent
from app.models.product import Environment
from app.repositories.audit_repo import AuditRepository
from app.repositories.catalog_repo import CatalogRepository
from app.repositories.incident_event_repo import IncidentTimeline
from app.schemas.gate import Decision, GateApproval
from app.services import approval_integrity
from app.services.decision_gate import DecisionGate, hold
from app.services.feature_flags import PLANNING_EXECUTE, is_enabled
from app.services.gate_input import build_gate_input, read_killswitch
from app.services.packs import fill_action_parameters, render_preview
from app.services.plans import step_is_rule_bound
from app.workflows import lifecycle
from app.workflows.types import (
    ActionRequest,
    ActionRunRef,
    ApprovalWorkflowInput,
    ExecuteResult,
    FinishActionRequest,
    PollResult,
    PrepareResult,
)

logger = logging.getLogger(__name__)

FINAL_STATUSES = ("succeeded", "failed", "refused", "precondition_failed", "abandoned")
SIGNAL_WAITS = (lifecycle.WAIT_KILLSWITCH, lifecycle.WAIT_AGENT, lifecycle.WAIT_SECURITY_HOLD)


@dataclass(frozen=True)
class ExecutorConfig:
    """What the executor needs, passed in so tests can choose their own: each environment's
    action endpoint from its saved System Map (story M-06), and Aegis's own limits from .env."""

    endpoints: EndpointLookup
    max_runtime_seconds: int
    escalate_after_seconds: int
    expire_after_seconds: int

    @classmethod
    def from_settings(cls) -> "ExecutorConfig":
        return cls(
            endpoints=MapEndpoints(async_session_factory, secret_box),
            max_runtime_seconds=settings.action_max_runtime_seconds,
            escalate_after_seconds=settings.approval_escalate_hours * 3600,
            expire_after_seconds=settings.approval_expire_hours * 3600,
        )


def _retryable(message: str) -> ApplicationError:
    return ApplicationError(message, type="ProductUnavailableError")


def _digest(value: Any) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


class ExecutorActivities:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        gate: DecisionGate,
        *,
        config: ExecutorConfig,
        signer: Callable[[], Signer] = load_signer,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.gate = gate
        self.config = config
        self._signer = signer
        self._transport = transport

    # --- prepare ---

    @activity.defn(name="prepare_action")
    async def prepare_action(self, request: ActionRequest) -> PrepareResult:
        key = lifecycle.idempotency_key(request.incident_id, request.attempt)
        incident_id = uuid.UUID(request.incident_id)
        async with self.session_factory() as session:
            proposal = (
                await session.execute(
                    select(ActionDecision).where(
                        ActionDecision.incident_id == incident_id,
                        ActionDecision.phase == "proposal",
                        ActionDecision.decision_seq == request.decision_seq,
                    )
                )
            ).scalar_one_or_none()
            planned = list(proposal.plan or []) if proposal is not None else []
            steps = max(len(planned), 1)
            existing = await self._run_by_key(session, key)
            if existing is not None:
                return await self._prepared(session, existing, steps)
            incident = await session.get(Incident, incident_id)
            if incident is None or incident.status in TERMINAL_STATES:
                return PrepareResult(
                    status=lifecycle.ACTION_NOT_EXECUTABLE, reason="incident_closed"
                )
            if not await is_enabled(
                session,
                PLANNING_EXECUTE,
                product_id=incident.product_id,
                environment_id=incident.environment_id,
            ):
                return PrepareResult(
                    status=lifecycle.ACTION_NOT_EXECUTABLE, reason="execution_disabled"
                )
            catalog = CatalogRepository(session)
            rule = await catalog.get_rule(incident.product_id, incident.rule_id)
            if not planned and rule is not None and rule.action_code:
                # A proposal from before plans: the rule's single action.
                planned = [
                    {
                        "code": rule.action_code,
                        "parameters": fill_action_parameters(
                            rule.action_parameters,
                            {
                                "entity": incident.entity,
                                "product": incident.product,
                                "environment": incident.environment,
                                "rule": incident.rule_id,
                            },
                        ),
                    }
                ]
            plan_actions = [
                await catalog.get_action(incident.product_id, str(step["code"])) for step in planned
            ]
            raised_by = await self._raised_by(session, incident_id)
            # Which boxes on the environment's System Map each step changes (story M-09).
            saved_map = await latest(session, incident.environment_id)
            map_body = saved_map.body if saved_map is not None else {}
            component = evidence_component(incident.diagnostic_pack)

            def boxes(a: Action) -> list[str]:
                return affected_boxes(
                    map_body, a.affects or [], component=component, rule=incident.rule_id
                )

        if proposal is None or request.step >= len(planned) or None in plan_actions:
            return await self._not_executable(incident_id, "no_mapped_action")
        actions = [a for a in plan_actions if a is not None]
        action = actions[request.step]
        parameters = dict(planned[request.step]["parameters"])
        problems = [
            e.message
            for e in Draft202012Validator(action.parameters_schema).iter_errors(parameters)
        ]
        if problems:
            return await self._not_executable(
                incident_id, "invalid_parameters", note="; ".join(problems)[:500]
            )
        endpoint = await self.config.endpoints(incident.product, incident.environment)
        if endpoint is None:
            return await self._not_executable(
                incident_id,
                "endpoint_unconfigured",
                note="The environment's System Map has no saved Action endpoint",
            )
        try:
            signer = self._signer()
        except SigningUnavailableError as exc:
            logger.error("Actions can't run: %s", exc)
            return await self._not_executable(incident_id, "signing_key_unavailable", note=str(exc))

        # The precondition of every step the approver agrees to, checked live now; a later step
        # is checked again just before its call.
        checked: list[tuple[bool | None, str | None]] = []
        for n, step_action in enumerate(actions):
            if n == request.step or (request.needs_approval and n > request.step):
                checked.append(
                    await self._precondition(
                        signer,
                        endpoint,
                        incident,
                        step_action,
                        dict(planned[n]["parameters"]),
                        approval_id=None,
                    )
                )
            else:
                checked.append((None, None))
        results = checked[request.step :] if request.needs_approval else [checked[request.step]]
        precondition_ok: bool | None = (
            None if any(ok is None for ok, _ in results) else all(ok for ok, _ in results)
        )
        # One step: the product's own words. Several: the first that doesn't hold, by its code.
        labelled = [
            (ok, f"{actions[request.step + n].code}: {why}") for n, (ok, why) in enumerate(results)
        ]
        precondition_reason = (
            results[0][1]
            if len(results) == 1
            else next((why for ok, why in labelled if not ok), "; ".join(w for _, w in labelled))
        )

        now = datetime.now(UTC)
        async with self.session_factory() as session:
            timeline = IncidentTimeline(session)
            locked = await timeline.lock(incident_id)
            if locked is None or locked.status in TERMINAL_STATES:
                return PrepareResult(
                    status=lifecycle.ACTION_NOT_EXECUTABLE, reason="incident_closed"
                )
            run = ActionRun(
                id=uuid.uuid4(),
                incident_id=incident_id,
                attempt=request.attempt,
                action_code=action.code,
                product=incident.product,
                environment=incident.environment,
                entity=incident.entity,
                parameters=parameters,
                idempotency_key=key,
                status="pending",
                step=request.step,
                approval_id=uuid.UUID(request.approval_id) if request.approval_id else None,
            )
            session.add(run)
            try:
                await session.flush()
            except IntegrityError:
                await session.rollback()
                return await self._busy_or_existing(key, steps)

            if request.needs_approval:
                url = f"{endpoint.url}{action.endpoint_path}"
                plan = [
                    {
                        "step": n,
                        "code": a.code,
                        "name": a.name,
                        "parameters": planned[n]["parameters"],
                        "preview": render_preview(a.preview or a.name, planned[n]["parameters"]),
                        "call": {
                            "method": "POST",
                            "url": f"{endpoint.url}{a.endpoint_path}",
                        },
                        "precondition": a.precondition,
                        "precondition_ok": checked[n][0],
                        "precondition_reason": checked[n][1],
                        "verification": a.verification,
                        "rollback": a.rollback,
                        "affected_systems": list(a.affected_systems),
                        "affects": list(a.affects or []),
                        "boxes": boxes(a),
                    }
                    for n, a in enumerate(actions)
                    if n >= request.step
                ]
                approval = Approval(
                    id=uuid.uuid4(),
                    incident_id=incident_id,
                    decision_id=proposal.id,
                    product=incident.product,
                    environment=incident.environment,
                    action_code=action.code,
                    entity=incident.entity,
                    parameters=parameters,
                    plan=plan,
                    fit=proposal.fit,
                    preview={
                        "method": "POST",
                        "url": url,
                        "action": f"{action.code} {action.name}",
                        "parameters": parameters,
                        "idempotency_key": key,
                        "affected_systems": list(action.affected_systems),
                        "boxes": boxes(action),
                        "rollback": action.rollback,
                    },
                    gate_check=proposal.check_no,
                    gate_reason=proposal.reason,
                    precondition_ok=precondition_ok,
                    precondition_reason=precondition_reason,
                    precondition_checked_at=now,
                    # A plan a person asked for is theirs, so they can't approve it (G30).
                    requested_by=proposal.requested_by or PLANNING_ACTOR.name,
                    raised_by=raised_by,
                    requested_at=now,
                    state="pending",
                    escalate_at=now + timedelta(seconds=self.config.escalate_after_seconds),
                    expires_at=now + timedelta(seconds=self.config.expire_after_seconds),
                    workflow_id="",
                )
                approval.workflow_id = lifecycle.approval_workflow_id(str(approval.id))
                session.add(approval)
                await session.flush()
                run.approval_id = approval.id
                locked.status = "AWAITING_APPROVAL"
                locked.outcome = "awaiting_approval"
                data = {
                    "approval_id": str(approval.id),
                    "action_code": action.code,
                    "entity": incident.entity,
                    "gate_check": proposal.check_no,
                    "gate_reason": proposal.reason,
                    "precondition_ok": precondition_ok,
                    "precondition_reason": precondition_reason,
                    "plan": [{"code": s["code"], "preview": s["preview"]} for s in plan],
                }
                await timeline.append(
                    incident_id, "APPROVAL_REQUESTED", actor=PLANNING_ACTOR, data=data
                )
                await AuditRepository(session).append_block(
                    "APPROVAL_REQUESTED",
                    {
                        **data,
                        "parameters": parameters,
                        "expires_at": approval.expires_at.isoformat(),
                    },
                    actor=PLANNING_ACTOR,
                    target_type="incident",
                    target_id=str(incident_id),
                    reason=f"Gate check {proposal.check_no}: {proposal.reason}",
                )
            await session.commit()
            result = await self._prepared(session, run, steps)
        if request.needs_approval:
            APPROVALS.labels(incident.product, incident.environment, "requested").inc()
        return result

    async def _prepared(self, session: AsyncSession, run: ActionRun, steps: int) -> PrepareResult:
        """The PrepareResult for an action run, also when a retried prepare finds it."""
        if run.status not in LIVE_STATUSES:
            return PrepareResult(status=lifecycle.ACTION_NOT_EXECUTABLE, reason="already_finished")
        approval_input: ApprovalWorkflowInput | None = None
        # A later step of a plan runs under the approval step 0 got: nothing more to wait for.
        if run.approval_id is not None and run.step == 0:
            approval = await session.get(Approval, run.approval_id)
            if approval is None:
                raise RuntimeError("the approval of this action run no longer exists")
            approval_input = ApprovalWorkflowInput(
                approval_id=str(approval.id),
                barred=[name for name in (approval.requested_by, approval.raised_by) if name],
                escalate_after_seconds=self.config.escalate_after_seconds,
                expire_after_seconds=self.config.expire_after_seconds,
            )
        return PrepareResult(
            status="ready",
            reason="prepared",
            action_run_id=str(run.id),
            approval=approval_input,
            max_runtime_seconds=self.config.max_runtime_seconds,
            steps=steps,
            approval_id=str(run.approval_id) if run.approval_id else None,
        )

    async def _busy_or_existing(self, key: str, steps: int) -> PrepareResult:
        async with self.session_factory() as session:
            existing = await self._run_by_key(session, key)
            if existing is not None:
                return await self._prepared(session, existing, steps)
        return PrepareResult(status=lifecycle.ACTION_ENTITY_BUSY, reason="entity_busy")

    async def _not_executable(
        self, incident_id: uuid.UUID, reason: str, *, note: str | None = None
    ) -> PrepareResult:
        """A setup problem stops the action before it starts; say so on the incident."""
        async with self.session_factory() as session:
            timeline = IncidentTimeline(session)
            incident = await timeline.lock(incident_id)
            if incident is not None and incident.status not in TERMINAL_STATES:
                data = {"reason": reason, "note": note}
                await timeline.append(
                    incident_id, "ACTION_REFUSED", actor=PLANNING_ACTOR, data=data
                )
                await AuditRepository(session).append_block(
                    "ACTION_REFUSED",
                    data,
                    actor=PLANNING_ACTOR,
                    target_type="incident",
                    target_id=str(incident_id),
                    reason=reason,
                )
                await session.commit()
        ACTION_REFUSALS.labels(reason=reason).inc()
        return PrepareResult(status=lifecycle.ACTION_NOT_EXECUTABLE, reason=reason)

    # --- execute ---

    @activity.defn(name="execute_action")
    async def execute_action(self, ref: ActionRunRef) -> ExecuteResult:
        run_id = uuid.UUID(ref.action_run_id)
        started_at = datetime.now(UTC)
        async with self.session_factory() as session:
            run = await session.get(ActionRun, run_id)
            if run is None:
                return ExecuteResult(status=lifecycle.ACTION_FAILED, reason="unknown_action_run")
            if run.execution_id is not None:
                # A retry after the product accepted the call.
                return ExecuteResult(
                    status="started", reason="already_started", execution_id=run.execution_id
                )
            if run.status in FINAL_STATUSES:
                return ExecuteResult(status=run.status, reason=run.reason or run.status)
            incident = await session.get(Incident, run.incident_id)
            environment = (
                await session.get(Environment, incident.environment_id) if incident else None
            )
            action = (
                await CatalogRepository(session).get_action(incident.product_id, run.action_code)
                if incident
                else None
            )
            approval = await session.get(Approval, run.approval_id) if run.approval_id else None
            checked_approval_id = approval.id if approval is not None else None
            proposal = await session.get(ActionDecision, approval.decision_id) if approval else None
            agent = (
                await session.execute(select(Agent).where(Agent.key == PLANNING_AGENT))
            ).scalar_one()
            if incident is None or environment is None or action is None:
                return ExecuteResult(
                    status=lifecycle.ACTION_FAILED, reason="incident_or_action_missing"
                )
            if incident.status in TERMINAL_STATES:
                return ExecuteResult(status=lifecycle.ACTION_REFUSED, reason="incident_closed")
            if approval is not None and approval.state != "approved":
                return ExecuteResult(status=lifecycle.ACTION_REFUSED, reason="not_approved")
            # The database alone can't make an approval: it needs its seal, and the call must be
            # one the approval covers. Anything else is held and audited, never run.
            unverified = (
                self._approval_problem(run, approval)
                if approval is not None
                else await self._unbound_auto_problem(session, run, incident)
            )
            may_execute = await is_enabled(
                session,
                PLANNING_EXECUTE,
                product_id=incident.product_id,
                environment_id=incident.environment_id,
            )
            gate_approval = (
                GateApproval(present=True, id=str(approval.id)) if approval is not None else None
            )
            killswitch = await read_killswitch(self.session_factory)
            try:
                gate_input = await build_gate_input(
                    session,
                    agent=agent,
                    incident=incident,
                    environment=environment,
                    action=action,
                    killswitch=killswitch,
                    now=started_at,
                    approval=gate_approval,
                    # A solution's plan a person asked for is decided at tier approve (G40).
                    # Any other plan runs at the tier Planning proposed it at (a new anomaly's
                    # incident is `investigate`, its plan `approve`): asking at the incident's
                    # tier would refuse, as manual_tier, what a person just approved.
                    tier=(
                        REQUESTED_TIER
                        if proposal is not None and proposal.solution_version is not None
                        else (proposal.tier if proposal is not None else None)
                    ),
                )
            except ValidationError:
                logger.exception("Gate input for action run %s is invalid", run_id)
                gate_input = None

        if unverified is not None:
            await self._refuse_unverified(run, checked_approval_id, unverified, started_at)
            return ExecuteResult(status=lifecycle.ACTION_REFUSED, reason=unverified)
        if not may_execute:
            decision = hold("execution_disabled")
        elif gate_input is None:
            decision = hold("invalid_input")
        else:
            decision = await self.gate.decide(gate_input)
        await self._record_pre_execution(run, gate_input, decision, started_at)

        if decision.outcome != "RUN":
            if run.call_attempted_at is not None:
                return ExecuteResult(
                    status=lifecycle.ACTION_FAILED, reason="interrupted_after_call"
                )
            wait = lifecycle.wait_for(decision.outcome, decision.reason) or lifecycle.WAIT_RETRY
            if decision.reason in ("killswitch", "killswitch_unreadable"):
                KILLSWITCH_REFUSALS.inc()
            return ExecuteResult(status=lifecycle.ACTION_REFUSED, reason=decision.reason, wait=wait)

        endpoint = await self.config.endpoints(run.product, run.environment)
        if endpoint is None:
            # Checked again just before the call: the map may have changed since approval.
            return ExecuteResult(
                status=lifecycle.ACTION_REFUSED,
                reason="endpoint_unconfigured",
                wait=lifecycle.WAIT_RETRY,
            )
        try:
            signer = self._signer()
        except SigningUnavailableError as exc:
            logger.error("Actions can't run: %s", exc)
            return ExecuteResult(
                status=lifecycle.ACTION_REFUSED,
                reason="signing_key_unavailable",
                wait=lifecycle.WAIT_RETRY,
            )

        approval_id = str(approval.id) if approval is not None else None
        ok, note = await self._precondition(
            signer, endpoint, incident, action, run.parameters, approval_id=approval_id
        )
        if ok is None:
            raise _retryable(f"Precondition for action run {run_id} could not be checked: {note}")
        if not ok:
            await self._note(run_id, note)
            return ExecuteResult(
                status=lifecycle.ACTION_PRECONDITION_FAILED, reason="precondition_failed"
            )

        # The kill switch is read once more immediately before the call (decision E12).
        if (await read_killswitch(self.session_factory)).on:
            KILLSWITCH_REFUSALS.inc()
            if run.call_attempted_at is not None:
                return ExecuteResult(
                    status=lifecycle.ACTION_FAILED, reason="interrupted_after_call"
                )
            return ExecuteResult(
                status=lifecycle.ACTION_REFUSED, reason="killswitch", wait=lifecycle.WAIT_KILLSWITCH
            )

        await self._mark_call_attempted(run_id, incident.id)
        token = action_token(
            signer,
            product=run.product,
            action_code=run.action_code,
            incident_id=str(run.incident_id),
            environment=run.environment,
            entity=run.entity,
            approval_id=approval_id,
        )
        client = self._client(endpoint)
        try:
            execution_id = await client.start(
                run.action_code, run.parameters, run.idempotency_key, token.token
            )
        except ProductUnavailableError as exc:
            raise _retryable(str(exc)) from exc
        except ProductRefusedError as problem:
            await self._note(run_id, f"{problem.code}: {problem.detail}"[:500])
            if problem.code == "precondition_failed":
                return ExecuteResult(
                    status=lifecycle.ACTION_PRECONDITION_FAILED, reason="precondition_failed"
                )
            return ExecuteResult(status=lifecycle.ACTION_FAILED, reason=problem.code[:64])

        await self._record_started(run_id, execution_id, token.jti, approval)
        return ExecuteResult(status="started", reason="started", execution_id=execution_id)

    @staticmethod
    def _approval_problem(run: ActionRun, approval: Approval) -> str | None:
        """Why an approved approval can't release this call, or None: its seal must be valid, and
        the call must be a step of the plan the seal covers."""
        problem = approval_integrity.check(approval)
        if problem is not None:
            return problem
        covered = [
            (str(s.get("code")), dict(s.get("parameters") or {})) for s in approval.plan or []
        ] or [(approval.action_code, dict(approval.parameters))]
        if (run.action_code, dict(run.parameters)) not in covered:
            return approval_integrity.INVALID
        return None

    @staticmethod
    async def _unbound_auto_problem(
        session: AsyncSession, run: ActionRun, incident: Incident
    ) -> str | None:
        """With no approval, only the rule's own step for this incident may run: its action and
        its target filled from the incident, whatever a plan in the database now says."""
        rule = await CatalogRepository(session).get_rule(incident.product_id, incident.rule_id)
        if step_is_rule_bound(rule, incident, run.step, run.action_code, run.parameters):
            return None
        return "plan_not_rule_bound"

    async def _refuse_unverified(
        self, run: ActionRun, approval_id: uuid.UUID | None, reason: str, started_at: datetime
    ) -> None:
        """Say on the log, the decision record, the timeline and the audit ledger that a call was
        held because its approval (or its plan, with none) could not be trusted."""
        message = approval_integrity.MESSAGES.get(
            reason,
            "No approval covers this call, and it is not the rule's own step for the incident: "
            "it needs a person's approval",
        )
        logger.error("Action run %s held: %s (%s)", run.id, reason, message)
        await self._record_pre_execution(run, None, hold(reason), started_at)
        async with self.session_factory() as session:
            timeline = IncidentTimeline(session)
            await timeline.lock(run.incident_id)
            data = {
                "reason": reason,
                "note": message,
                "action_run_id": str(run.id),
                "approval_id": str(approval_id) if approval_id else None,
                "action_code": run.action_code,
            }
            await timeline.append(
                run.incident_id, "ACTION_REFUSED", actor=PLANNING_ACTOR, data=data
            )
            await AuditRepository(session).append_block(
                "ACTION_REFUSED",
                data,
                actor=PLANNING_ACTOR,
                target_type="incident",
                target_id=str(run.incident_id),
                reason=message,
            )
            await session.commit()
        ACTION_REFUSALS.labels(reason=reason).inc()

    async def _record_pre_execution(
        self,
        run: ActionRun,
        gate_input: Any,
        decision: Decision,
        started_at: datetime,
    ) -> None:
        input_doc = gate_input.model_dump(mode="json") if gate_input is not None else None
        async with self.session_factory() as session:
            row = ActionDecision(
                id=uuid.uuid4(),
                incident_id=run.incident_id,
                decision_seq=run.attempt,
                agent_key=PLANNING_AGENT,
                action_code=run.action_code,
                entity=run.entity,
                phase="pre_execution",
                outcome=decision.outcome,
                check_no=decision.check,
                reason=decision.reason,
                policy_version=decision.policy_version,
                input=input_doc,
                input_digest=_digest(input_doc) if input_doc is not None else None,
                evaluated_at=started_at,
                latency_ms=int((datetime.now(UTC) - started_at).total_seconds() * 1000),
            )
            session.add(row)
            await session.flush()
            stored = await session.get(ActionRun, run.id)
            if stored is not None:
                stored.pre_execution_decision_id = row.id
            await session.commit()

    async def _mark_call_attempted(self, run_id: uuid.UUID, incident_id: uuid.UUID) -> None:
        """Before the call: the incident is Executing, and a retry will know a call may have
        reached the product."""
        async with self.session_factory() as session:
            timeline = IncidentTimeline(session)
            incident = await timeline.lock(incident_id)
            run = await session.get(ActionRun, run_id)
            if run is None:
                raise RuntimeError("the action run no longer exists")
            first_call = run.call_attempted_at is None
            run.call_attempted_at = run.call_attempted_at or datetime.now(UTC)
            if incident is not None and incident.status not in TERMINAL_STATES and first_call:
                incident.status = "EXECUTING"
                incident.outcome = "running"
                await timeline.append(
                    incident_id,
                    "ACTION_STARTED",
                    actor=PLANNING_ACTOR,
                    data={
                        "action_run_id": str(run.id),
                        "action_code": run.action_code,
                        "idempotency_key": run.idempotency_key,
                    },
                )
            await session.commit()

    async def _record_started(
        self,
        run_id: uuid.UUID,
        execution_id: str,
        jti: str,
        approval: Approval | None,
    ) -> None:
        now = datetime.now(UTC)
        async with self.session_factory() as session:
            run = await session.get(ActionRun, run_id)
            if run is None:
                raise RuntimeError("the action run no longer exists")
            run.status = "running"
            run.execution_id = execution_id
            run.token_jti = jti
            run.started_at = now
            await AuditRepository(session).append_block(
                "ACTION_EXECUTED",
                {
                    "action_run_id": str(run.id),
                    "action_code": run.action_code,
                    "entity": run.entity,
                    "parameters": run.parameters,
                    "idempotency_key": run.idempotency_key,
                    "execution_id": execution_id,
                    "token_jti": jti,
                    "approval_id": str(approval.id) if approval else None,
                    "approved_by": approval.decided_by if approval else None,
                    "pre_execution_decision_id": str(run.pre_execution_decision_id),
                },
                actor=PLANNING_ACTOR,
                target_type="incident",
                target_id=str(run.incident_id),
                reason=f"{run.action_code} called; the product accepted it",
            )
            await session.commit()
        if approval is not None and approval.decided_at is not None:
            APPROVAL_TO_CALL.observe(max((now - approval.decided_at).total_seconds(), 0.0))

    # --- poll ---

    @activity.defn(name="poll_execution")
    async def poll_execution(self, ref: ActionRunRef) -> PollResult:
        async with self.session_factory() as session:
            run = await session.get(ActionRun, uuid.UUID(ref.action_run_id))
        if run is None or run.execution_id is None:
            return PollResult(status="failed")
        endpoint = await self.config.endpoints(run.product, run.environment)
        if endpoint is None:
            raise _retryable(f"No action endpoint on the map of {run.product}/{run.environment}")
        try:
            signer = self._signer()
        except SigningUnavailableError as exc:
            raise _retryable(str(exc)) from exc
        token = action_token(
            signer,
            product=run.product,
            action_code=run.action_code,
            incident_id=str(run.incident_id),
            environment=run.environment,
            entity=run.entity,
            approval_id=str(run.approval_id) if run.approval_id else None,
        )
        try:
            status, detail = await self._client(endpoint).execution_status(
                run.execution_id, token.token
            )
        except ProductUnavailableError as exc:
            raise _retryable(str(exc)) from exc
        except ProductRefusedError as problem:
            await self._note(run.id, f"{problem.code}: {problem.detail}"[:500])
            return PollResult(status="failed")
        if status != "running":
            async with self.session_factory() as session:
                stored = await session.get(ActionRun, run.id)
                if stored is not None:
                    stored.detail = {"product_detail": redact_sensitive_data(detail)}
                    await session.commit()
        return PollResult(status=status)

    # --- finish ---

    @activity.defn(name="finish_action")
    async def finish_action(self, request: FinishActionRequest) -> None:
        """Record how the attempt ended, in one transaction, and release the entity."""
        result = request.result
        async with self.session_factory() as session:
            run = await session.get(ActionRun, uuid.UUID(request.action_run_id))
            if run is None:
                return
            timeline = IncidentTimeline(session)
            incident = await timeline.lock(run.incident_id)
            run = (
                await session.execute(
                    select(ActionRun)
                    .where(ActionRun.id == run.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalar_one()
            if run.finished_at is not None:
                return
            now = datetime.now(UTC)
            run.finished_at = now
            run.reason = request.reason[:64]
            open_incident = incident is not None and incident.status not in TERMINAL_STATES
            data: dict[str, Any] = {
                "action_run_id": str(run.id),
                "action_code": run.action_code,
                "result": result,
                "reason": request.reason,
                "execution_id": run.execution_id,
                "note": run.note,
            }
            audit = AuditRepository(session)
            event: str | None = None
            block: str | None = None

            if result == lifecycle.ACTION_VERIFIED:
                run.status = "succeeded"
                event, block = "ACTION_SUCCEEDED", "ACTION_VERIFIED"
            elif result == lifecycle.ACTION_FAILED:
                run.status = "failed"
                event, block = "ACTION_FAILED", "ACTION_FAILED"
                if open_incident and incident is not None:
                    incident.status = "FAILED"
                    incident.outcome = "ran_failed"
            elif result == lifecycle.ACTION_REFUSED:
                run.status = "refused"
                event, block = "ACTION_REFUSED", "ACTION_REFUSED"
                ACTION_REFUSALS.labels(reason=request.reason[:64]).inc()
                if open_incident and incident is not None:
                    incident.status = "HELD" if request.wait in SIGNAL_WAITS else "OPEN"
                    incident.outcome = "refused"
            elif result == lifecycle.ACTION_PRECONDITION_FAILED:
                run.status = "precondition_failed"
                event, block = "ACTION_REFUSED", "ACTION_PRECONDITION_FAILED"
                if open_incident and incident is not None:
                    incident.status = "OPEN"
                    incident.outcome = "precondition_failed"
            else:
                # Rejected, expired or cancelled before any call: the approval's own entries
                # tell the story; the attempt is simply abandoned.
                run.status = "abandoned"
                if result == lifecycle.ACTION_EXPIRED and open_incident and incident is not None:
                    incident.status = "OPEN"
                    incident.outcome = "expired"
                if result == lifecycle.ACTION_REJECTED and open_incident and incident is not None:
                    # G28: open again with its rejection, for people to decide what next.
                    incident.status = "OPEN"
                    incident.outcome = "rejected"
            if (
                run.step > 0
                and result in (lifecycle.ACTION_REFUSED, lifecycle.ACTION_PRECONDITION_FAILED)
                and open_incident
                and incident is not None
            ):
                # Part of the plan has run: it stops here and people look (G22).
                incident.status = "FAILED"
                incident.outcome = "ran_failed"
            if run.step:
                data["step"] = run.step

            if event is not None and incident is not None:
                await timeline.append(incident.id, event, actor=PLANNING_ACTOR, data=data)
            if block is not None:
                await audit.append_block(
                    block,
                    data,
                    actor=PLANNING_ACTOR,
                    target_type="incident",
                    target_id=str(run.incident_id),
                    reason=request.reason,
                )
            await session.commit()
        ACTIONS.labels(run.product, run.environment, run.action_code, result).inc()

    # --- helpers ---

    def _client(self, endpoint: ActionEndpoint) -> ProductClient:
        return ProductClient(
            endpoint.url,
            timeout_seconds=endpoint.timeout_seconds,
            transport=self._transport,
            headers=endpoint.headers,
            client_cert_pem=endpoint.client_cert_pem,
        )

    async def _precondition(
        self,
        signer: Signer,
        endpoint: ActionEndpoint,
        incident: Incident,
        action: Action,
        parameters: dict[str, Any],
        *,
        approval_id: str | None,
    ) -> tuple[bool | None, str | None]:
        """Whether the precondition holds now: (True|False, reason), or (None, why it
        couldn't be checked)."""
        token = action_token(
            signer,
            product=incident.product,
            action_code=action.code,
            incident_id=str(incident.id),
            environment=incident.environment,
            entity=incident.entity,
            approval_id=approval_id,
        )
        try:
            return await self._client(endpoint).check_precondition(
                action.code, parameters, token.token
            )
        except ProductUnavailableError as exc:
            logger.warning("Precondition check failed: %s", exc)
            return None, "The product could not be reached"
        except ProductRefusedError as problem:
            return False, f"{problem.code}: {problem.detail}"[:500]

    async def _note(self, run_id: uuid.UUID, note: str | None) -> None:
        async with self.session_factory() as session:
            run = await session.get(ActionRun, run_id)
            if run is not None:
                run.note = note
                await session.commit()

    @staticmethod
    async def _run_by_key(session: AsyncSession, key: str) -> ActionRun | None:
        stmt = select(ActionRun).where(ActionRun.idempotency_key == key)
        return (await session.execute(stmt)).scalar_one_or_none()

    @staticmethod
    async def _raised_by(session: AsyncSession, incident_id: uuid.UUID) -> str | None:
        """The person who raised the incident, if a person did."""
        stmt = (
            select(IncidentEvent.actor, IncidentEvent.actor_type)
            .where(IncidentEvent.incident_id == incident_id, IncidentEvent.type == "DETECTED")
            .limit(1)
        )
        row = (await session.execute(stmt)).first()
        return row[0] if row is not None and row[1] == "user" else None
