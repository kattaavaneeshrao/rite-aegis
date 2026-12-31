"""The decisions Oversight reviews (Aegis v2 B7): where they are read from, and the context each
review is given.

Every kind of decision lives in its own table, so each table is a *source* with its own cursor
(`oversight_cursors`): a pass reads the rows made since the cursor into the review queue
(`oversight_queue`), oldest first, and moves the cursor on. The queue, not the cursor, holds what
waits: a paused environment or a spent hourly cap leaves decisions in it, and the cursors keep
moving, so nothing is read twice or missed.

    detection_decisions   Detect (non-shadow): known fault, new anomaly or noise
    incident_solutions    Diagnose: a cause, steps and risks (a draft that failed its checks and
                          was never shown is not reviewed)
    action_decisions      Planning's proposals (plan, code change needed, no plan; the gate's
                          answer for the plan is in the context) and the gate's last check before
                          an action runs
    approvals             a person approved or rejected a plan (with the reason and instruction)
    solution_feedback     a person accepted, edited or rejected a diagnosis
    incident_events       a person took an incident to do by hand, or closed it
    incident_verifications  Verify's finished results (passed, or failed with what happens next)
    fix_records           a person approved or rejected a fix record Verify drafted

A new kind of decision is one more entry in SOURCES and one more builder in BUILDERS (and a
cursor row in a migration, or it starts an hour back).

A row is read only once it is `SETTLE` old, so a transaction that wrote it with an earlier
timestamp and commits a moment later is not stepped over by the cursor.
"""

import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, and_, desc, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.action_run import ActionRun
from app.models.approval import Approval
from app.models.audit import AuditBlock
from app.models.decision import ActionDecision
from app.models.detection import DetectionCandidate, DetectionDecision
from app.models.incident import Incident
from app.models.incident_event import IncidentEvent
from app.models.oversight import OversightCursor, OversightQueue
from app.models.solution import IncidentSolution, SolutionFeedback
from app.models.verification import FixRecord, IncidentVerification
from app.remediation.fit import evidence_lines
from app.services.people_names import people_by_email, person_label

# A decision is read once it is this old (see the module's note).
SETTLE = timedelta(seconds=10)
# The most one source reads into the queue in one pass.
BATCH = 200
# Where a source starts reading when it has no cursor yet.
FIRST_LOOKBACK = timedelta(hours=1)
NIL = uuid.UUID(int=0)
PERSON_EVENTS = ("MANUAL_TAKEN", "CLOSED")


@dataclass(frozen=True)
class Found:
    """One decision seen in a source: what the queue needs to know about it."""

    table: str
    id: str
    at: datetime
    product: str
    environment: str
    incident_id: uuid.UUID | None
    agent: str
    kind: str
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class Context:
    """What one review is given: the decision, what it relied on, and the incident."""

    summary: str
    decision: dict[str, Any]
    evidence: dict[str, Any]
    incident: dict[str, Any] | None = None
    incident_id: uuid.UUID | None = None
    incident_ref: str | None = None
    audit_block_id: uuid.UUID | None = None


def cut(text: str | None, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def compact(value: Any, limit: int = 1500) -> Any:
    """`value` as it is, or as cut JSON text when it would take more than `limit` characters."""
    if value is None:
        return None
    text = json.dumps(value, default=str, sort_keys=True)
    return value if len(text) <= limit else text[: limit - 1] + "…"


def incident_facts(incident: Incident) -> dict[str, Any]:
    return {
        "key": incident.incident_key,
        "title": cut(incident.title, 200),
        "summary": cut(incident.summary, 255),
        "rule": incident.rule_id,
        "entity": incident.entity,
        "priority": incident.priority,
        "tier": incident.tier,
        "status": incident.status,
        "outcome": incident.outcome,
        "classification": incident.classification,
        "confidence": incident.confidence,
        "detected_reasoning": cut(incident.reasoning, 600) or None,
        "first_seen": incident.first_seen_at.isoformat(),
        "evidence_lines": [
            cut(line, 300) for line in evidence_lines(incident.diagnostic_pack)[-8:]
        ],
    }


# --- Reading new decisions -------------------------------------------------------------------

Fetch = Callable[[AsyncSession, datetime, uuid.UUID, datetime, int], Awaitable[list[Found]]]


def _after(at_col: Any, id_col: Any, at: datetime, last: uuid.UUID) -> ColumnElement[bool]:
    return or_(at_col > at, and_(at_col == at, id_col > last))


async def _detection(
    session: AsyncSession, at: datetime, last: uuid.UUID, until: datetime, limit: int
) -> list[Found]:
    rows = (
        (
            await session.execute(
                select(DetectionDecision)
                .where(
                    DetectionDecision.shadow.is_(False),
                    DetectionDecision.decided_at <= until,
                    _after(DetectionDecision.decided_at, DetectionDecision.id, at, last),
                )
                .order_by(DetectionDecision.decided_at, DetectionDecision.id)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    workflows = {r.incident_workflow_id for r in rows if r.incident_workflow_id}
    incidents: dict[str, uuid.UUID] = {}
    if workflows:
        found = await session.execute(
            select(Incident.workflow_id, Incident.id).where(Incident.workflow_id.in_(workflows))
        )
        incidents = dict(found.tuples().all())
    return [
        Found(
            "detection_decisions",
            str(r.id),
            r.decided_at,
            r.product,
            r.environment,
            incidents.get(r.incident_workflow_id or ""),
            "detect",
            "detection",
        )
        for r in rows
    ]


async def _solutions(
    session: AsyncSession, at: datetime, last: uuid.UUID, until: datetime, limit: int
) -> list[Found]:
    rows = (
        await session.execute(
            select(IncidentSolution, Incident.product, Incident.environment)
            .join(Incident, Incident.id == IncidentSolution.incident_id)
            .where(
                IncidentSolution.rejected.is_(False),
                IncidentSolution.created_at <= until,
                _after(IncidentSolution.created_at, IncidentSolution.id, at, last),
            )
            .order_by(IncidentSolution.created_at, IncidentSolution.id)
            .limit(limit)
        )
    ).all()
    return [
        Found(
            "incident_solutions",
            str(s.id),
            s.created_at,
            product,
            environment,
            s.incident_id,
            "diagnose",
            "diagnosis",
        )
        for s, product, environment in rows
    ]


async def _actions(
    session: AsyncSession, at: datetime, last: uuid.UUID, until: datetime, limit: int
) -> list[Found]:
    rows = (
        await session.execute(
            select(ActionDecision, Incident.product, Incident.environment)
            .join(Incident, Incident.id == ActionDecision.incident_id)
            .where(
                ActionDecision.evaluated_at <= until,
                _after(ActionDecision.evaluated_at, ActionDecision.id, at, last),
            )
            .order_by(ActionDecision.evaluated_at, ActionDecision.id)
            .limit(limit)
        )
    ).all()
    return [
        Found(
            "action_decisions",
            str(a.id),
            a.evaluated_at,
            product,
            environment,
            a.incident_id,
            "gate" if a.phase == "pre_execution" else "planning",
            "gate" if a.phase == "pre_execution" else "plan",
        )
        for a, product, environment in rows
    ]


async def _approvals(
    session: AsyncSession, at: datetime, last: uuid.UUID, until: datetime, limit: int
) -> list[Found]:
    rows = (
        (
            await session.execute(
                select(Approval)
                .where(
                    Approval.state.in_(("approved", "rejected")),
                    Approval.decided_at.is_not(None),
                    Approval.decided_at <= until,
                    _after(Approval.decided_at, Approval.id, at, last),
                )
                .order_by(Approval.decided_at, Approval.id)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    return [
        Found(
            "approvals",
            str(a.id),
            a.decided_at or a.requested_at,  # decided_at is not null: filtered above
            a.product,
            a.environment,
            a.incident_id,
            "person",
            "approval" if a.state == "approved" else "rejection",
        )
        for a in rows
    ]


async def _feedback(
    session: AsyncSession, at: datetime, last: uuid.UUID, until: datetime, limit: int
) -> list[Found]:
    rows = (
        await session.execute(
            select(SolutionFeedback, Incident.product, Incident.environment)
            .join(Incident, Incident.id == SolutionFeedback.incident_id)
            .where(
                SolutionFeedback.given_at <= until,
                _after(SolutionFeedback.given_at, SolutionFeedback.id, at, last),
            )
            .order_by(SolutionFeedback.given_at, SolutionFeedback.id)
            .limit(limit)
        )
    ).all()
    return [
        Found(
            "solution_feedback",
            str(f.id),
            f.given_at,
            product,
            environment,
            f.incident_id,
            "person",
            "other",
        )
        for f, product, environment in rows
    ]


async def _events(
    session: AsyncSession, at: datetime, last: uuid.UUID, until: datetime, limit: int
) -> list[Found]:
    rows = (
        await session.execute(
            select(IncidentEvent, Incident.product, Incident.environment)
            .join(Incident, Incident.id == IncidentEvent.incident_id)
            .where(
                IncidentEvent.type.in_(PERSON_EVENTS),
                IncidentEvent.actor_type == "user",
                IncidentEvent.occurred_at <= until,
                _after(IncidentEvent.occurred_at, IncidentEvent.id, at, last),
            )
            .order_by(IncidentEvent.occurred_at, IncidentEvent.id)
            .limit(limit)
        )
    ).all()
    return [
        Found(
            "incident_events",
            str(e.id),
            e.occurred_at,
            product,
            environment,
            e.incident_id,
            "person",
            "other",
        )
        for e, product, environment in rows
    ]


async def _verifications(
    session: AsyncSession, at: datetime, last: uuid.UUID, until: datetime, limit: int
) -> list[Found]:
    rows = (
        await session.execute(
            select(IncidentVerification, Incident.product, Incident.environment)
            .join(Incident, Incident.id == IncidentVerification.incident_id)
            .where(
                IncidentVerification.state.in_(("verified", "failed")),
                IncidentVerification.finished_at.is_not(None),
                IncidentVerification.finished_at <= until,
                _after(IncidentVerification.finished_at, IncidentVerification.id, at, last),
            )
            .order_by(IncidentVerification.finished_at, IncidentVerification.id)
            .limit(limit)
        )
    ).all()
    return [
        Found(
            "incident_verifications",
            str(v.id),
            v.finished_at or v.started_at,  # finished_at is not null: filtered above
            product,
            environment,
            v.incident_id,
            "verify",
            "verify",
        )
        for v, product, environment in rows
    ]


async def _fix_records(
    session: AsyncSession, at: datetime, last: uuid.UUID, until: datetime, limit: int
) -> list[Found]:
    rows = (
        (
            await session.execute(
                select(FixRecord)
                .where(
                    FixRecord.status.in_(("approved", "rejected")),
                    FixRecord.decided_at.is_not(None),
                    FixRecord.decided_at <= until,
                    _after(FixRecord.decided_at, FixRecord.id, at, last),
                )
                .order_by(FixRecord.decided_at, FixRecord.id)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    return [
        Found(
            "fix_records",
            str(r.id),
            r.decided_at or r.drafted_at,  # decided_at is not null: filtered above
            r.product,
            r.environment,
            r.incident_id,
            "person",
            "other",
        )
        for r in rows
    ]


SOURCES: dict[str, Fetch] = {
    "detection_decisions": _detection,
    "incident_solutions": _solutions,
    "action_decisions": _actions,
    "approvals": _approvals,
    "solution_feedback": _feedback,
    "incident_events": _events,
    "incident_verifications": _verifications,
    "fix_records": _fix_records,
}


async def enqueue_new(session: AsyncSession, now: datetime) -> int:
    """Read what each source has recorded since its cursor into the review queue, and move the
    cursor on. The number of decisions queued. The caller commits."""
    until = now - SETTLE
    queued = 0
    for name, fetch in SOURCES.items():
        cursor = await session.get(OversightCursor, name, with_for_update=True)
        if cursor is None:
            cursor = OversightCursor(source=name, cursor_at=now - FIRST_LOOKBACK, cursor_id="")
            session.add(cursor)
        last = uuid.UUID(cursor.cursor_id) if cursor.cursor_id else NIL
        found = await fetch(session, cursor.cursor_at, last, until, BATCH)
        if not found:
            continue
        await session.execute(
            pg_insert(OversightQueue)
            .values(
                [
                    {
                        "decision_table": f.table,
                        "decision_id": f.id,
                        "product": f.product,
                        "environment": f.environment,
                        "incident_id": f.incident_id,
                        "agent": f.agent,
                        "decision_kind": f.kind,
                        "decided_at": f.at,
                        "enqueued_at": now,
                        "detail": f.detail,
                    }
                    for f in found
                ]
            )
            .on_conflict_do_nothing()
        )
        cursor.cursor_at, cursor.cursor_id = found[-1].at, found[-1].id
        queued += len(found)
    return queued


# --- The context of one review ---------------------------------------------------------------


async def _block(
    session: AsyncSession,
    incident_id: uuid.UUID | None,
    event_types: tuple[str, ...],
    near: datetime,
    *,
    payload_key: str | None = None,
    payload_value: str | None = None,
) -> uuid.UUID | None:
    """The ledger block that records the decision, when one can be found: the incident's block of
    one of these types whose payload names the decision, else the one closest in time."""
    if incident_id is None:
        return None
    stmt = select(AuditBlock.id).where(
        AuditBlock.target_type == "incident",
        AuditBlock.target_id == str(incident_id),
        AuditBlock.event_type.in_(event_types),
    )
    if payload_key and payload_value:
        stmt = stmt.where(AuditBlock.payload[payload_key].astext == payload_value)
    block = await session.scalar(
        stmt.order_by(func.abs(func.extract("epoch", AuditBlock.timestamp - near))).limit(1)
    )
    return block


async def _incident(session: AsyncSession, incident_id: uuid.UUID | None) -> Incident | None:
    return await session.get(Incident, incident_id) if incident_id else None


def _steps(plan: Any) -> list[dict[str, Any]]:
    """A plan's steps as a review reads them: what, on what, and the gate's answer for each."""
    steps: list[dict[str, Any]] = []
    if isinstance(plan, list):
        for step in plan[:8]:
            if isinstance(step, dict):
                steps.append(
                    {
                        k: step[k]
                        for k in ("code", "name", "parameters", "preview", "outcome", "check")
                        if k in step
                    }
                )
    return steps


async def _ctx_detection(session: AsyncSession, row: OversightQueue) -> Context | None:
    d = await session.get(DetectionDecision, uuid.UUID(row.decision_id))
    if d is None:
        return None
    candidate = await session.get(DetectionCandidate, d.candidate_id)
    evidence: dict[str, Any] = {}
    if candidate is not None:
        body = candidate.body or {}
        evidence = {
            "kind": candidate.kind,
            "component": candidate.component,
            "entity": candidate.entity,
            "rule_code": candidate.rule_code,
            "match": candidate.match,
            "seen": body.get("count"),
            "persisted_minutes": candidate.persisted_minutes,
            "details": compact(body.get("details"), 600),
            "lines": [
                cut(str(e.get("line", "")), 300)
                for e in (body.get("evidence") or [])[:10]
                if isinstance(e, dict)
            ],
        }
    incident = await _incident(session, row.incident_id)
    what = d.outcome.replace("_", " ")
    rule = f" ({d.rule_code})" if d.rule_code else ""
    target = d.entity or (candidate.component if candidate else "?")
    priority = "" if d.outcome == "noise" else f", priority {d.priority}"
    summary = f"Detect decided {what}{rule} on {target}{priority}: {cut(d.reasoning, 160)}"
    return Context(
        summary=cut(summary, 400),
        decision={
            "outcome": d.outcome,
            "decided_by": d.decided_by,
            "rule_code": d.rule_code,
            "entity": d.entity,
            "priority": d.priority,
            "confidence": d.confidence,
            "reasoning": cut(d.reasoning, 1500),
            "fallback_reason": d.fallback_reason,
        },
        evidence=evidence,
        incident=incident_facts(incident) if incident else None,
        incident_id=incident.id if incident else None,
        incident_ref=incident.incident_key if incident else None,
        audit_block_id=await _candidate_block(session, d.candidate_id),
    )


async def _candidate_block(session: AsyncSession, candidate_id: str) -> uuid.UUID | None:
    block: uuid.UUID | None = await session.scalar(
        select(AuditBlock.id)
        .where(
            AuditBlock.event_type == "DETECTION_DECIDED",
            AuditBlock.target_type == "candidate",
            AuditBlock.target_id == candidate_id,
        )
        .order_by(desc(AuditBlock.sequence_number))
        .limit(1)
    )
    return block


async def _ctx_solution(session: AsyncSession, row: OversightQueue) -> Context | None:
    s = await session.get(IncidentSolution, uuid.UUID(row.decision_id))
    if s is None:
        return None
    incident = await _incident(session, s.incident_id)
    failed = [c for c in (s.validation or []) if isinstance(c, dict) and not c.get("ok")]
    return Context(
        summary=cut(
            f"Diagnose v{s.version} ({s.path} path, confidence {s.confidence}): "
            f"{cut(s.cause, 220)}",
            400,
        ),
        decision={
            "version": s.version,
            "source": s.source,
            "path": s.path,
            "cause": cut(s.cause, 1500),
            "steps": [cut(str(x), 300) for x in (s.steps or [])[:8]],
            "risks": [cut(str(x), 300) for x in (s.risks or [])[:6]],
            "confidence": s.confidence,
            "thin_evidence": s.thin_evidence,
            "citations": [
                {k: c.get(k) for k in ("id", "kind", "title", "ref") if isinstance(c, dict)}
                for c in (s.citations or [])[:6]
            ],
            "recommended_plan": [
                step.get("code") for step in (s.recommended_plan or []) if isinstance(step, dict)
            ],
            "note": cut(s.note, 300) or None,
            "diagnose_timed_out": s.diagnose_timed_out,
        },
        evidence={
            "investigation": compact(s.investigation, 2000),
            "failed_checks": failed[:5],
            "scope": compact(s.scope, 800),
        },
        incident=incident_facts(incident) if incident else None,
        incident_id=s.incident_id,
        incident_ref=incident.incident_key if incident else None,
        audit_block_id=await _block(
            session, s.incident_id, ("SOLUTION_PROPOSED", "SOLUTION_REJECTED"), s.created_at
        ),
    )


async def _ctx_action(session: AsyncSession, row: OversightQueue) -> Context | None:
    a = await session.get(ActionDecision, uuid.UUID(row.decision_id))
    if a is None:
        return None
    incident = await _incident(session, a.incident_id)
    if a.phase == "pre_execution":
        # The last check has no block of its own: the call's block names it (none when refused).
        block = await _block(
            session,
            a.incident_id,
            ("ACTION_EXECUTED",),
            a.evaluated_at,
            payload_key="pre_execution_decision_id",
            payload_value=str(a.id),
        )
    else:
        block = await _block(
            session,
            a.incident_id,
            ("ACTION_DECIDED",),
            a.evaluated_at,
            payload_key="decision_id",
            payload_value=str(a.id),
        )
    common: dict[str, Any] = {
        "incident": incident_facts(incident) if incident else None,
        "incident_id": a.incident_id,
        "incident_ref": incident.incident_key if incident else None,
        "audit_block_id": block,
    }
    if a.phase == "pre_execution":
        gate_input = a.input if isinstance(a.input, dict) else {}
        approval = gate_input.get("approval")
        return Context(
            summary=cut(
                f"The gate's last check before {a.action_code or 'an action'} on {a.entity}: "
                f"{a.outcome} at check {a.check_no} ({a.reason})",
                400,
            ),
            decision={
                "outcome": a.outcome,
                "check": a.check_no,
                "reason": a.reason,
                "action": a.action_code,
                "entity": a.entity,
                "would_be": a.would_be_outcome,
                "policy_version": a.policy_version,
                # Said outright, not left to the (cut) gate input: an approval is what releases
                # the supervised and approval checks, and the tier is the plan's, not the
                # incident's.
                "approval_present": bool(isinstance(approval, dict) and approval.get("present")),
                "tier_asked_at": gate_input.get("tier"),
                "env_mode": gate_input.get("env_mode"),
            },
            evidence={"gate_input": compact(a.input, 2500)},
            **common,
        )
    kind = a.plan_kind or ("action_plan" if a.plan else "no_plan")
    steps = _steps(a.plan)
    codes = " then ".join(s.get("code", "?") for s in steps)
    what = {
        "action_plan": f"proposed {codes or a.action_code or 'a plan'}",
        "code_change_needed": "said a code change is needed",
        "no_plan": "found no plan",
    }[kind]
    return Context(
        summary=cut(
            f"Planning (round {a.round}) {what} on {a.entity}; the gate answered {a.outcome} "
            f"({a.reason}); fit {a.fit_score}, tier {a.tier}",
            400,
        ),
        decision={
            "kind": kind,
            "round": a.round,
            "plan": steps,
            "fit_score": a.fit_score,
            "tier": a.tier,
            "fit": compact(a.fit, 800),
            "code_change": cut(a.code_change, 800) or None,
            "no_plan_reason": cut(a.no_plan_reason, 800) or None,
            "instruction_it_followed": cut(a.instruction, 500) or None,
            "gate_outcome": a.outcome,
            "gate_check": a.check_no,
            "gate_reason": a.reason,
            "requested_by": a.requested_by,
        },
        evidence={"gate_input": compact(a.input, 1500)},
        **common,
    )


async def _ctx_approval(session: AsyncSession, row: OversightQueue) -> Context | None:
    a = await session.get(Approval, uuid.UUID(row.decision_id))
    if a is None:
        return None
    incident = await _incident(session, a.incident_id)
    decided = a.decided_at or a.requested_at
    return Context(
        summary=cut(
            f"{await person_label(session, a.decided_by)} {a.state} {a.action_code} on {a.entity}: "
            f"{cut(a.decision_reason, 200)}",
            400,
        ),
        decision={
            "state": a.state,
            "decided_by": a.decided_by,
            "decision_reason": cut(a.decision_reason, 1000),
            "instruction_for_planning": cut(a.decision_instruction, 1000) or None,
            "requested_by": a.requested_by,
        },
        evidence={
            "action": a.action_code,
            "entity": a.entity,
            "plan": _steps(a.plan),
            "parameters": compact(a.parameters, 600),
            "preview": compact(a.preview, 600),
            "fit": compact(a.fit, 800),
            "gate_reason": a.gate_reason,
            "precondition_ok": a.precondition_ok,
            "precondition_reason": cut(a.precondition_reason, 400) or None,
        },
        incident=incident_facts(incident) if incident else None,
        incident_id=a.incident_id,
        incident_ref=incident.incident_key if incident else None,
        audit_block_id=await _block(
            session,
            a.incident_id,
            ("ACTION_APPROVED", "ACTION_REJECTED"),
            decided,
            payload_key="approval_id",
            payload_value=str(a.id),
        ),
    )


async def _ctx_feedback(session: AsyncSession, row: OversightQueue) -> Context | None:
    f = await session.get(SolutionFeedback, uuid.UUID(row.decision_id))
    if f is None:
        return None
    solution = await session.get(IncidentSolution, f.solution_id)
    incident = await _incident(session, f.incident_id)
    return Context(
        summary=cut(
            f"{await person_label(session, f.given_by)} {f.verdict}ed diagnosis v{f.version}: "
            f"{cut(f.note, 200)}",
            400,
        ),
        decision={
            "verdict": f.verdict,
            "note": cut(f.note, 800) or None,
            "edited_text": cut(f.edited_text, 800) or None,
            "expected_plan": f.expected_plan,
            "given_by": f.given_by,
        },
        evidence={
            "diagnosis_cause": cut(solution.cause, 800) if solution else None,
            "diagnosis_confidence": solution.confidence if solution else None,
        },
        incident=incident_facts(incident) if incident else None,
        incident_id=f.incident_id,
        incident_ref=incident.incident_key if incident else None,
    )


# What a close means, by the reason the incident records for it. A person closing an incident
# without a fix is a normal, deliberate act; the review is told which kind this one was.
CLOSE_MEANING = {
    "closed_by_user": (
        "a person closed the incident without a fix: nothing was verified as fixed, and the "
        "note is their reason (a test is over, a duplicate, handled elsewhere, a new run)"
    ),
    "manual_fix": "a person did the fix by hand and pressed Done; the note says what they did",
    "dismissed": "a person dismissed a suspected incident as not real; the note says why",
    "approval_rejected": "closed because the proposed action was rejected by a person",
}
# How many of the timeline's last events before a close a review is shown.
EVENTS_BEFORE = 6


async def _state_at_close(
    session: AsyncSession, incident_id: uuid.UUID, seq: int, at: datetime
) -> dict[str, Any]:
    """What was happening on the incident the moment a person closed it: the timeline's last
    events, whether an action was running, and Verify's last result. The
    incident's own status, read at review time, only says CLOSED."""
    events = (
        (
            await session.execute(
                select(IncidentEvent)
                .where(IncidentEvent.incident_id == incident_id, IncidentEvent.seq < seq)
                .order_by(IncidentEvent.seq.desc())
                .limit(EVENTS_BEFORE)
            )
        )
        .scalars()
        .all()
    )
    running = (
        await session.execute(
            select(ActionRun.action_code, ActionRun.entity).where(
                ActionRun.incident_id == incident_id,
                ActionRun.started_at.is_not(None),
                ActionRun.started_at <= at,
                or_(
                    and_(ActionRun.finished_at.is_(None), ActionRun.status == "running"),
                    ActionRun.finished_at > at,
                ),
            )
        )
    ).all()
    verification = (
        await session.execute(
            select(IncidentVerification)
            .where(
                IncidentVerification.incident_id == incident_id,
                IncidentVerification.started_at <= at,
            )
            .order_by(IncidentVerification.started_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    last_verify: dict[str, Any] | None = None
    if verification is not None:
        over = verification.finished_at is not None and verification.finished_at <= at
        last_verify = {
            "attempt": verification.attempt,
            "state": verification.state if over else "checking",
            "next": verification.next if over else None,
            "failed_checks": [
                cut(str(c.get("detail") or c.get("name") or ""), 200)
                for c in verification.checks or []
                if isinstance(c, dict) and c.get("status") == "failed"
            ][:4]
            if over
            else [],
        }
    return {
        "last_events_before_close": [
            {"type": e.type, "by": e.actor if e.actor_type == "user" else "aegis"}
            for e in reversed(events)
        ],
        "action_running": [{"action": code, "entity": entity} for code, entity in running],
        "last_verification": last_verify,
    }


async def _ctx_event(session: AsyncSession, row: OversightQueue) -> Context | None:
    e = await session.get(IncidentEvent, uuid.UUID(row.decision_id))
    if e is None:
        return None
    incident = await _incident(session, e.incident_id)
    data = e.data or {}
    who = await person_label(session, e.actor)
    person = (await people_by_email(session, [e.actor])).get(e.actor.strip().lower())
    role = ", ".join(person.roles) if person and person.roles else None
    if e.type == "MANUAL_TAKEN":
        what = "took the incident to do by hand"
        note = cut(str(data.get("reason") or ""), 300)
        decision: dict[str, Any] = {
            "event": e.type,
            "by": e.actor,
            "by_role": role,
            "meaning": "a person took the incident on to do by hand; the note is their reason",
            "note": note or None,
            "note_given": bool(note),
        }
    else:
        what = "closed the incident"
        code = str(data.get("close_reason") or "")
        note = cut(str(data.get("reason") or ""), 300)
        decision = {
            "event": e.type,
            "by": e.actor,
            "by_role": role,
            "close_reason": code or None,
            "meaning": CLOSE_MEANING.get(code, "a person closed the incident"),
            "note": note or None,
            "note_given": bool(note),
            "state_at_close": await _state_at_close(session, e.incident_id, e.seq, e.occurred_at),
        }
    return Context(
        summary=cut(f"{who} {what}" + (f": {note}" if note else ""), 400),
        decision=decision,
        evidence={},
        incident=incident_facts(incident) if incident else None,
        incident_id=e.incident_id,
        incident_ref=incident.incident_key if incident else None,
        audit_block_id=await _block(session, e.incident_id, (e.type,), e.occurred_at),
    )


async def _ctx_verification(session: AsyncSession, row: OversightQueue) -> Context | None:
    v = await session.get(IncidentVerification, uuid.UUID(row.decision_id))
    if v is None:
        return None
    incident = await _incident(session, v.incident_id)
    run = await session.get(ActionRun, v.action_run_id) if v.action_run_id else None
    finished = v.finished_at or v.ends_at
    watched = max(0, int((finished - v.started_at).total_seconds()))
    passed = v.state == "verified"
    checks = [
        {
            "name": cut(str(c.get("name")), 80),
            "kind": c.get("kind"),
            "status": c.get("status"),
            "detail": cut(str(c.get("detail") or ""), 300),
        }
        for c in (v.checks or [])[:8]
        if isinstance(c, dict)
    ]
    result = "passed" if passed else f"failed ({(v.next or 'no next step').replace('_', ' ')})"
    summary = (
        f"Verify attempt {v.attempt} {result} after watching {watched} of {v.window_seconds} "
        f"seconds; {len(checks)} checks: " + ", ".join(f"{c['name']} {c['status']}" for c in checks)
    )
    if v.next == "waiting_for_people":
        block_types: tuple[str, ...] = ("VERIFY_GAVE_UP", "VERIFY_FAILED")
    else:
        block_types = ("VERIFY_PASSED",) if passed else ("VERIFY_FAILED",)
    return Context(
        summary=cut(summary, 400),
        decision={
            "result": "passed" if passed else "failed",
            "attempt": v.attempt,
            "next": v.next,
            "window_seconds": v.window_seconds,
            "watched_seconds": watched,
            "checks": checks,
        },
        evidence={
            "action": run.action_code if run else None,
            "action_entity": run.entity if run else None,
        },
        incident=incident_facts(incident) if incident else None,
        incident_id=v.incident_id,
        incident_ref=incident.incident_key if incident else None,
        audit_block_id=await _block(session, v.incident_id, block_types, finished),
    )


async def _ctx_fix_record(session: AsyncSession, row: OversightQueue) -> Context | None:
    r = await session.get(FixRecord, uuid.UUID(row.decision_id))
    if r is None:
        return None
    incident = await _incident(session, r.incident_id)
    decided = r.decided_at or r.drafted_at
    return Context(
        summary=cut(
            f"{await person_label(session, r.decided_by)} {r.status} the fix record "
            f"'{cut(r.title, 120)}': "
            f"{cut(r.decision_reason, 200)}",
            400,
        ),
        decision={
            "kind": "fix_record",
            "status": r.status,
            "decided_by": r.decided_by,
            "decision_reason": cut(r.decision_reason, 500) or None,
            "drafted_by": r.drafted_by,
        },
        evidence={
            "title": cut(r.title, 200),
            "root_cause": cut(r.root_cause, 800),
            "resolution": cut(r.resolution, 800),
            "resolution_type": r.resolution_type,
            "actions": compact(r.actions, 400),
            "verification_outcome": r.verification_outcome,
            "evidence_summary": cut(r.evidence_summary, 800) or None,
        },
        incident=incident_facts(incident) if incident else None,
        incident_id=r.incident_id,
        incident_ref=incident.incident_key if incident else r.incident_ref,
        audit_block_id=await _block(
            session,
            r.incident_id,
            ("FIX_RECORD_APPROVED", "FIX_RECORD_REJECTED"),
            decided,
            payload_key="fix_record_id",
            payload_value=str(r.id),
        ),
    )


BUILDERS: dict[str, Callable[[AsyncSession, OversightQueue], Awaitable[Context | None]]] = {
    "detection_decisions": _ctx_detection,
    "incident_solutions": _ctx_solution,
    "action_decisions": _ctx_action,
    "approvals": _ctx_approval,
    "solution_feedback": _ctx_feedback,
    "incident_events": _ctx_event,
    "incident_verifications": _ctx_verification,
    "fix_records": _ctx_fix_record,
}


async def build_context(session: AsyncSession, row: OversightQueue) -> Context | None:
    """The context of the queued decision; None when its row is gone (a retention clean-up)."""
    builder = BUILDERS.get(row.decision_table)
    return await builder(session, row) if builder else None


__all__ = [
    "BATCH",
    "BUILDERS",
    "SETTLE",
    "SOURCES",
    "Context",
    "Found",
    "build_context",
    "enqueue_new",
    "incident_facts",
]
