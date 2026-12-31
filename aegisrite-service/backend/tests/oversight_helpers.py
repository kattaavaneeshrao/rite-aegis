"""Builders shared by the Oversight and Audit review tests (Aegis v2 B7): decisions of each kind
written straight to the tables Oversight reads, and a stand-in model that judges them."""

import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from itertools import count
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.gateway import LLMGateway
from app.ai.models import stand_in
from app.ai.providers import ProviderRequest
from app.models.approval import Approval
from app.models.decision import ActionDecision
from app.models.detection import DetectionCandidate, DetectionDecision
from app.models.incident import Incident
from app.models.incident_event import IncidentEvent
from app.models.oversight import OversightReview
from app.models.solution import IncidentSolution, SolutionFeedback
from app.models.verification import FixRecord, IncidentVerification
from app.oversight.review import REVIEW_TASK, OversightActivities
from tests.incident_helpers import execute_sql, raise_incident

# Decisions are made in the hour before this, so a pass at NOW reads them all.
NOW = datetime(2026, 10, 30, 10, 0, tzinfo=UTC)
STAND_IN_ID = "0f6a3c1e-5b7d-4e2a-9c41-8d2f7a6b0e01"
Factory = async_sessionmaker[AsyncSession]


def minutes_ago(minutes: float) -> datetime:
    return NOW - timedelta(minutes=minutes)


class Judge:
    """A stand-in model for a review: it records what it was sent, and answers `ok` unless the
    text it was sent holds one of the marker words, which make it answer concern or serious."""

    def __init__(self, *, serious: str = "SERIOUSMARK", concern: str = "CONCERNMARK") -> None:
        self.serious, self.concern = serious, concern
        self.seen: list[str] = []
        self.requests: list[ProviderRequest] = []

    def __call__(self, request: ProviderRequest) -> dict[str, Any]:
        text = "\n".join(m["content"] for m in request.messages)
        self.seen.append(text)
        self.requests.append(request)
        if self.serious in text:
            verdict = "serious"
        elif self.concern in text:
            verdict = "concern"
        else:
            verdict = "ok"
        return {
            "verdict": verdict,
            "reason": f"Judged {verdict} by the stand-in model.",
            "checks": ["evidence against the decision: compared"],
        }


def judge_gateway(judge: Judge) -> LLMGateway:
    return stand_in({REVIEW_TASK: judge})


def reviewer(
    factory: Factory,
    judge: Judge | None = None,
    *,
    llm: LLMGateway | None = None,
    at: datetime = NOW,
) -> OversightActivities:
    # Each look at the clock is a millisecond later, so reviews made in one pass have an order.
    calls = count()
    return OversightActivities(
        factory,
        llm=llm or judge_gateway(judge or Judge()),
        now=lambda: at + timedelta(milliseconds=next(calls)),
    )


async def link_model(factory: Factory, agent: str = "oversight") -> None:
    await execute_sql(
        factory,
        "UPDATE agents SET ai_model_id = CAST(:m AS uuid) WHERE key = :k",
        m=STAND_IN_ID,
        k=agent,
    )


async def pause_oversight(
    factory: Factory, environment: str | None = None, *, agent: str = "oversight"
) -> None:
    """Pause the agent everywhere (RiteSync), or in one environment of it."""
    env = (
        "(SELECT id FROM environments WHERE key = :e AND product_id = "
        "(SELECT id FROM products WHERE key = 'RITESYNC'))"
        if environment
        else "NULL"
    )
    await execute_sql(
        factory,
        "INSERT INTO agent_controls (id, agent_id, product_id, environment_id, paused, "
        "forced_shadow, allow_list, limits, updated_by) SELECT gen_random_uuid(), a.id, "
        f"(SELECT id FROM products WHERE key = 'RITESYNC'), {env}, true, false, '{{}}', "
        "'{}'::jsonb, 'tests' FROM agents a WHERE a.key = :k",
        k=agent,
        **({"e": environment} if environment else {}),
    )


async def unpause_oversight(factory: Factory, *, agent: str = "oversight") -> None:
    await execute_sql(
        factory,
        "DELETE FROM agent_controls c USING agents a WHERE c.agent_id = a.id AND a.key = :k",
        k=agent,
    )


async def make_incident(factory: Factory, **changes: Any) -> Incident:
    incident_id, _ = await raise_incident(factory, **changes)
    async with factory() as session:
        incident = await session.get(Incident, uuid.UUID(incident_id))
        assert incident is not None
        return incident


async def close_incident(
    factory: Factory,
    incident: Incident,
    *,
    at: datetime,
    outcome: str = "ran_verified",
    status: str = "RESOLVED",
    close_reason: str | None = "action_verified",
) -> None:
    await execute_sql(
        factory,
        "UPDATE incidents SET status = :s, outcome = :o, close_reason = :c, closed_at = :a "
        "WHERE id = CAST(:i AS uuid)",
        s=status,
        o=outcome,
        c=close_reason,
        a=at,
        i=str(incident.id),
    )


def _id26() -> str:
    return uuid.uuid4().hex[:26].upper()


async def add_detection(
    factory: Factory,
    *,
    at: datetime,
    outcome: str = "known_fault",
    reasoning: str = "A rule matched the lines.",
    environment: str = "LOCAL_STACK",
    incident: Incident | None = None,
    shadow: bool = False,
    rule: str | None = "F01",
    lines: tuple[str, ...] = ("502 Error: Bad Gateway",),
) -> uuid.UUID:
    candidate = _id26()
    async with factory() as session:
        session.add(
            DetectionCandidate(
                id=candidate,
                product="RITESYNC",
                environment=environment,
                kind="rule_match",
                rule_code=rule,
                match="full",
                component="ritesync-loader",
                entity="INV_SUPPLY",
                group_key=f"g-{candidate}",
                first_seen=at,
                last_seen=at,
                persisted_minutes=0,
                body={
                    "count": len(lines),
                    "details": {},
                    "evidence": [{"line": line, "component": "ritesync-loader"} for line in lines],
                },
                status="incident" if outcome != "noise" else "dismissed",
                workflow_id=f"candidate-{candidate}",
                raised_at=at,
            )
        )
        decision = DetectionDecision(
            id=uuid.uuid4(),
            candidate_id=candidate,
            product="RITESYNC",
            environment=environment,
            workflow_id=f"candidate-{candidate}",
            decided_by="agent",
            outcome=outcome,
            rule_code=rule,
            entity="INV_SUPPLY",
            priority=None if outcome == "noise" else "HIGH",
            confidence=0.9,
            reasoning=reasoning,
            incident_workflow_id=incident.workflow_id if incident else None,
            latency_ms=10,
            shadow=shadow,
            decided_at=at,
        )
        session.add(decision)
        await session.commit()
        return decision.id


async def add_solution(
    factory: Factory,
    incident: Incident,
    *,
    at: datetime,
    version: int = 1,
    rejected: bool = False,
    cause: str = "The loader's extraction timed out against the source.",
) -> uuid.UUID:
    async with factory() as session:
        solution = IncidentSolution(
            id=uuid.uuid4(),
            incident_id=incident.id,
            version=version,
            source="agent",
            cause=cause,
            steps=["Re-queue the extraction"],
            risks=[],
            confidence=0.8,
            citations=[],
            recommended_plan=[{"code": "A01"}],
            validation=[],
            thin_evidence=False,
            rejected=rejected,
            path="straight",
            latency_ms=100,
            created_at=at,
        )
        session.add(solution)
        await session.commit()
        return solution.id


async def add_action(
    factory: Factory,
    incident: Incident,
    *,
    at: datetime,
    phase: str = "proposal",
    outcome: str = "NEEDS_APPROVAL",
    entity: str = "INV_SUPPLY",
    plan_kind: str | None = "action_plan",
    plan: list[dict[str, Any]] | None = None,
    seq: int = 1,
    gate_input: dict[str, Any] | None = None,
) -> uuid.UUID:
    async with factory() as session:
        decision = ActionDecision(
            id=uuid.uuid4(),
            incident_id=incident.id,
            decision_seq=seq,
            agent_key="planning",
            action_code="A01",
            entity=entity,
            phase=phase,
            outcome=outcome,
            check_no=8,
            reason="approval_required",
            policy_version="test",
            input=gate_input if gate_input is not None else {"action": "A01", "tier": "approve"},
            evaluated_at=at,
            latency_ms=5,
            plan=plan
            if plan is not None
            else [
                {
                    "code": "A01",
                    "name": "Re-queue",
                    "parameters": {"table": entity},
                    "preview": f"Re-queue {entity}",
                    "outcome": outcome,
                    "check": 8,
                }
            ],
            plan_kind=plan_kind if phase == "proposal" else None,
            fit_score=0.82,
            tier="approve",
            round=1,
        )
        session.add(decision)
        await session.commit()
        return decision.id


async def add_approval(
    factory: Factory,
    incident: Incident,
    decision_id: uuid.UUID,
    *,
    at: datetime,
    state: str = "approved",
    reason: str = "The maintenance window is open.",
    instruction: str | None = None,
) -> uuid.UUID:
    async with factory() as session:
        approval = Approval(
            id=uuid.uuid4(),
            incident_id=incident.id,
            decision_id=decision_id,
            product="RITESYNC",
            environment="LOCAL_STACK",
            action_code="A01",
            entity="INV_SUPPLY",
            parameters={"table": "INV_SUPPLY"},
            preview={"text": "Re-queue INV_SUPPLY"},
            plan=[{"code": "A01", "preview": "Re-queue INV_SUPPLY"}],
            gate_check=8,
            gate_reason="approval_required",
            requested_by="oncall@rite.digital",
            requested_at=at - timedelta(minutes=5),
            state=state,
            decided_by="lead@rite.digital",
            decided_at=at,
            decision_reason=reason,
            decision_instruction=instruction,
            escalate_at=at + timedelta(hours=1),
            expires_at=at + timedelta(hours=4),
            workflow_id=f"approval:{uuid.uuid4()}",
        )
        session.add(approval)
        await session.commit()
        return approval.id


async def add_feedback(
    factory: Factory, incident: Incident, solution_id: uuid.UUID, *, at: datetime
) -> uuid.UUID:
    async with factory() as session:
        feedback = SolutionFeedback(
            id=uuid.uuid4(),
            solution_id=solution_id,
            incident_id=incident.id,
            version=1,
            verdict="reject",
            note="The cause is the source database, not the loader.",
            given_by="lead@rite.digital",
            given_at=at,
        )
        session.add(feedback)
        await session.commit()
        return feedback.id


async def add_manual_take(factory: Factory, incident: Incident, *, at: datetime) -> uuid.UUID:
    async with factory() as session:
        event = IncidentEvent(
            id=uuid.uuid4(),
            incident_id=incident.id,
            seq=900,
            type="MANUAL_TAKEN",
            occurred_at=at,
            actor="lead@rite.digital",
            actor_type="user",
            data={"by": "lead@rite.digital", "reason": "I will do it by hand"},
        )
        session.add(event)
        await session.commit()
        return event.id


async def add_verification(
    factory: Factory,
    incident: Incident,
    *,
    at: datetime,
    state: str = "verified",
    attempt: int = 1,
    next_step: str | None = None,
    window_seconds: int = 60,
) -> uuid.UUID:
    """A finished Verify result: passed (`verified`), or `failed` with what happens next."""
    next_step = next_step or ("resolved" if state == "verified" else "retry_diagnose")
    passed = state == "verified"
    async with factory() as session:
        verification = IncidentVerification(
            id=uuid.uuid4(),
            incident_id=incident.id,
            attempt=attempt,
            state=state,
            window_seconds=window_seconds,
            started_at=at - timedelta(seconds=window_seconds),
            ends_at=at,
            finished_at=at,
            start_seq=800,
            checks=[
                {
                    "name": "Rule quiet",
                    "kind": "rule_quiet",
                    "status": "ok" if passed else "failed",
                    "detail": "F01 did not fire again for INV_SUPPLY"
                    if passed
                    else "F01 fired again for INV_SUPPLY",
                },
                {"name": "Probe", "kind": "probe", "status": "ok", "detail": "The box answers"},
            ],
            next=next_step,
        )
        session.add(verification)
        await session.commit()
        return verification.id


async def add_fix_record(
    factory: Factory,
    incident: Incident,
    *,
    at: datetime,
    status: str = "approved",
    reason: str = "Matches what the team did.",
) -> uuid.UUID:
    """A fix record Verify drafted; `pending` has no decision yet."""
    decided = status != "pending"
    async with factory() as session:
        record = FixRecord(
            id=uuid.uuid4(),
            incident_id=incident.id,
            incident_ref=incident.incident_key,
            product="RITESYNC",
            environment="LOCAL_STACK",
            title="INV_SUPPLY loader stalled",
            root_cause="A stale lock on INV_SUPPLY stopped the loader.",
            resolution="Re-queued INV_SUPPLY; the loader caught up.",
            resolution_type="action",
            verification_outcome="verified",
            actions=["A01 Re-queue INV_SUPPLY"],
            evidence_summary="502 errors stopped after the re-queue.",
            drafted_by="verify",
            drafted_at=at - timedelta(minutes=5),
            status=status,
            decided_by="lead@rite.digital" if decided else None,
            decided_at=at if decided else None,
            decision_reason=reason if decided else None,
        )
        session.add(record)
        await session.commit()
        return record.id


async def reviews(factory: Factory) -> list[OversightReview]:
    async with factory() as session:
        rows = await session.execute(
            select(OversightReview).order_by(OversightReview.reviewed_at, OversightReview.id)
        )
        return list(rows.scalars())


def decision_text(judge: Judge, needle: str) -> str:
    """The request the judge saw that holds `needle`."""
    found = [text for text in judge.seen if needle in text]
    assert found, f"no review was sent with {needle!r}"
    return found[0]


Responder = Callable[[ProviderRequest], Any]
