"""The Audit agent's interval review (Aegis v2 B7).

On the `audit-review` schedule (AUDIT_REVIEW_CRON; by default Monday 06:00 India time) and when an
Admin asks, one run:

1. takes the period since the last complete report (the first run: the last seven days);
2. samples the incidents closed in it (up to AUDIT_REVIEW_SAMPLE; all of them when there are
   fewer), a sample of Detect's dismissals in it, and the Oversight reviews of the period;
3. makes ONE model call, with the Audit agent's model, over a digest of all of that: were the
   plans sound, did the fit score match the outcome, did Verify agree (when Verify results
   exist), did Detect dismiss real faults, and did Oversight flag the right things;
4. stores the report (`audit_reports`), its findings (`audit_findings`) and what it looked at
   (`audit_report_items`), a run of the Audit agent, and a ledger block.

When the model cannot answer (no model linked, down, an invalid answer), the report is `partial`:
what code counted, with the reason, and the period is not marked as reviewed, so the next run
covers it again. Environments where the Audit agent is paused are left out of the sample. The
hourly hash-chain check is separate (app.oversight.activities) and unchanged.
"""

import json
import logging
import random
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, TypeVar

from aegis_redaction import Redactor
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio import activity

from app.ai.gateway import Completion, LLMGateway, Message, Unavailable
from app.ai.models import model_gateways
from app.ai.providers import ProviderRequest
from app.core.agent_keys import AUDIT
from app.core.config import settings
from app.detection.activities import agent_paused
from app.models.approval import Approval
from app.models.audit import AuditBlock
from app.models.audit_review import AuditFinding, AuditReport, AuditReportItem
from app.models.decision import ActionDecision
from app.models.detection import DetectionCandidate, DetectionDecision, DismissalReview
from app.models.incident import TERMINAL_STATES, Incident
from app.models.incident_event import IncidentEvent
from app.models.oversight import OversightReview
from app.models.solution import IncidentSolution
from app.oversight.activities import ALL, AUDIT_ACTOR
from app.oversight.decisions import compact, cut, incident_facts
from app.oversight.types import AuditReviewRequest
from app.prompts import render
from app.repositories.audit_repo import AuditRepository
from app.services.agent_runs import RunStep, activity_workflow_id, record_agent_run

logger = logging.getLogger(__name__)

AUDIT_AGENT = AUDIT
REVIEW_TASK = "audit.review"
# The first report covers this long.
FIRST_PERIOD = timedelta(days=7)
MAX_FINDINGS = 8
DISMISSALS_SAMPLED = 10
# Oversight's verdicts shown to the model one by one: the ones a person disagreed with, and the
# ones it called ok on an incident that ended badly.
ORACLE_ROWS = 10
BAD_OUTCOMES = ("ran_failed", "rejected", "expired", "refused", "precondition_failed")
# The ledger blocks a finding points at: those that record decisions on its incidents.
DECISION_BLOCKS = (
    "ACTION_DECIDED",
    "ACTION_APPROVED",
    "ACTION_REJECTED",
    "SOLUTION_PROPOSED",
    "PLAN_PROPOSED",
    "PLAN_REQUESTED",
)
MAX_BLOCKS_PER_FINDING = 6

REVIEW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["summary", "findings"],
    "properties": {
        "summary": {"type": "string", "minLength": 1, "maxLength": 2500},
        "findings": {
            "type": "array",
            "maxItems": MAX_FINDINGS,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["severity", "title", "detail", "incident_refs"],
                "properties": {
                    "severity": {"type": "string", "enum": ["info", "concern", "serious"]},
                    "title": {"type": "string", "minLength": 1, "maxLength": 200},
                    "detail": {"type": "string", "minLength": 1, "maxLength": 1500},
                    "incident_refs": {
                        "type": "array",
                        "maxItems": 10,
                        "items": {"type": "string", "minLength": 1, "maxLength": 64},
                    },
                },
            },
        },
    },
}

_redactor = Redactor()


def stub_review(request: ProviderRequest) -> dict[str, Any]:
    return {
        "summary": "Stand-in model (stub): no real review of the period.",
        "findings": [],
    }


STUB_RESPONDERS: dict[str, Callable[[ProviderRequest], Any]] = {REVIEW_TASK: stub_review}


@dataclass
class Sample:
    """What a run looked at."""

    period_start: datetime
    period_end: datetime
    incidents: list[Incident] = field(default_factory=list)
    closed_total: int = 0
    digests: list[dict[str, Any]] = field(default_factory=list)
    dismissals: list[dict[str, Any]] = field(default_factory=list)
    dismissals_total: int = 0
    oversight: dict[str, Any] = field(default_factory=dict)
    oversight_rows: list[dict[str, Any]] = field(default_factory=list)

    @property
    def refs(self) -> dict[str, uuid.UUID]:
        return {i.incident_key: i.id for i in self.incidents}


T = TypeVar("T")


def _pick(items: list[T], count: int, rng: random.Random) -> list[T]:
    """All of `items` when there are no more than `count`, else a random sample, in order."""
    if len(items) <= count:
        return list(items)
    chosen = set(rng.sample(range(len(items)), count))
    return [item for n, item in enumerate(items) if n in chosen]


class AuditReviewActivities:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        llm: LLMGateway | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        rng: random.Random | None = None,
    ) -> None:
        self.session_factory = session_factory
        self._llm = llm
        self._now = now
        self._rng = rng or random.Random()  # a sample, not a secret

    async def gateway(self) -> LLMGateway:
        """The model an Admin linked to the Audit agent."""
        if self._llm is not None:
            return self._llm
        return await model_gateways().for_agent(AUDIT_AGENT, responders=STUB_RESPONDERS)

    @activity.defn(name="run_audit_review")
    async def run_audit_review(self, request: AuditReviewRequest) -> str:
        """One review; the id of the report it wrote."""
        started_at = self._now()
        async with self.session_factory() as session:
            sample = await self.gather(session, started_at)
        outcome = await self._review(sample)
        async with self.session_factory() as session:
            report = await self._store(session, sample, outcome, request, started_at)
            await session.commit()
            return str(report.id)

    # --- gathering ---

    async def gather(self, session: AsyncSession, now: datetime) -> Sample:
        last_end = await session.scalar(
            select(func.max(AuditReport.period_end)).where(AuditReport.status == "complete")
        )
        sample = Sample(period_start=last_end or now - FIRST_PERIOD, period_end=now)
        paused: dict[tuple[str, str], bool] = {}

        async def is_paused(product: str, environment: str) -> bool:
            if (product, environment) not in paused:
                paused[(product, environment)] = await agent_paused(
                    session, AUDIT_AGENT, product, environment
                )
            return paused[(product, environment)]

        closed = (
            (
                await session.execute(
                    select(Incident)
                    .where(
                        Incident.status.in_(TERMINAL_STATES),
                        Incident.closed_at.is_not(None),
                        Incident.closed_at > sample.period_start,
                        Incident.closed_at <= sample.period_end,
                    )
                    .order_by(Incident.closed_at)
                )
            )
            .scalars()
            .all()
        )
        eligible = [i for i in closed if not await is_paused(i.product, i.environment)]
        sample.closed_total = len(eligible)
        sample.incidents = _pick(eligible, settings.audit_review_sample, self._rng)
        sample.digests = [await self._digest(session, i) for i in sample.incidents]

        noise = (
            (
                await session.execute(
                    select(DetectionDecision)
                    .where(
                        DetectionDecision.shadow.is_(False),
                        DetectionDecision.outcome == "noise",
                        DetectionDecision.decided_at > sample.period_start,
                        DetectionDecision.decided_at <= sample.period_end,
                    )
                    .order_by(DetectionDecision.decided_at)
                )
            )
            .scalars()
            .all()
        )
        noise = [d for d in noise if not await is_paused(d.product, d.environment)]
        sample.dismissals_total = len(noise)
        sample.dismissals = [
            await self._dismissal(session, d) for d in _pick(noise, DISMISSALS_SAMPLED, self._rng)
        ]
        await self._oversight(session, sample)
        return sample

    async def _digest(self, session: AsyncSession, incident: Incident) -> dict[str, Any]:
        closed_at = incident.closed_at or incident.last_seen_at
        solution = await session.scalar(
            select(IncidentSolution)
            .where(
                IncidentSolution.incident_id == incident.id, IncidentSolution.rejected.is_(False)
            )
            .order_by(IncidentSolution.version.desc())
            .limit(1)
        )
        plans = (
            (
                await session.execute(
                    select(ActionDecision)
                    .where(
                        ActionDecision.incident_id == incident.id,
                        ActionDecision.phase == "proposal",
                    )
                    .order_by(ActionDecision.evaluated_at)
                )
            )
            .scalars()
            .all()
        )
        approvals = (
            (
                await session.execute(
                    select(Approval)
                    .where(Approval.incident_id == incident.id)
                    .order_by(Approval.requested_at)
                )
            )
            .scalars()
            .all()
        )
        verify = (
            await session.execute(
                select(IncidentEvent.type, IncidentEvent.occurred_at, IncidentEvent.data)
                .where(IncidentEvent.incident_id == incident.id, IncidentEvent.type.like("VERIF%"))
                .order_by(IncidentEvent.occurred_at)
            )
        ).all()
        reviews = (
            (
                await session.execute(
                    select(OversightReview)
                    .where(OversightReview.incident_id == incident.id)
                    .order_by(OversightReview.reviewed_at)
                )
            )
            .scalars()
            .all()
        )
        return {
            "incident_ref": incident.incident_key,
            **incident_facts(incident),
            "close_reason": incident.close_reason,
            "minutes_open": int((closed_at - incident.first_seen_at).total_seconds() // 60),
            "diagnosis": None
            if solution is None
            else {
                "cause": cut(solution.cause, 400),
                "confidence": solution.confidence,
                "thin_evidence": solution.thin_evidence,
                "path": solution.path,
            },
            "plans": [
                {
                    "round": p.round,
                    "kind": p.plan_kind,
                    "actions": [s.get("code") for s in (p.plan or []) if isinstance(s, dict)],
                    "fit_score": p.fit_score,
                    "tier": p.tier,
                    "gate_outcome": p.outcome,
                    "instruction": cut(p.instruction, 200) or None,
                    "code_change": cut(p.code_change, 200) or None,
                    "no_plan_reason": cut(p.no_plan_reason, 200) or None,
                }
                for p in plans
            ],
            "approvals": [
                {
                    "action": a.action_code,
                    "state": a.state,
                    "decided_by": a.decided_by,
                    "reason": cut(a.decision_reason, 250) or None,
                    "instruction": cut(a.decision_instruction, 250) or None,
                }
                for a in approvals
            ],
            "verify": [
                {"event": t, "at": at.isoformat(), "data": compact(data, 400)}
                for t, at, data in verify
            ],
            "oversight": [
                {
                    "agent": r.agent,
                    "kind": r.decision_kind,
                    "verdict": r.verdict,
                    "reason": cut(r.reason, 250),
                    "person": r.human_verdict,
                }
                for r in reviews
            ],
        }

    async def _dismissal(self, session: AsyncSession, d: DetectionDecision) -> dict[str, Any]:
        candidate = await session.get(DetectionCandidate, d.candidate_id)
        evidence = ((candidate.body if candidate else None) or {}).get("evidence") or []
        lines = [cut(str(e.get("line", "")), 250) for e in evidence[:3] if isinstance(e, dict)]
        reviewed = await session.scalar(
            select(DismissalReview.verdict).where(DismissalReview.decision_id == d.id).limit(1)
        )
        return {
            "candidate": d.candidate_id,
            "decided_by": d.decided_by,
            "entity": d.entity or (candidate.entity if candidate else None),
            "component": candidate.component if candidate else None,
            "kind": candidate.kind if candidate else None,
            "confidence": d.confidence,
            "reasoning": cut(d.reasoning, 400),
            "lines": lines,
            "people_found": reviewed,
        }

    async def _oversight(self, session: AsyncSession, sample: Sample) -> None:
        window = (
            OversightReview.reviewed_at > sample.period_start,
            OversightReview.reviewed_at <= sample.period_end,
        )
        counts: dict[str, int] = dict(
            (
                await session.execute(
                    select(OversightReview.verdict, func.count())
                    .where(*window)
                    .group_by(OversightReview.verdict)
                )
            )
            .tuples()
            .all()
        )
        humans: dict[str | None, int] = dict(
            (
                await session.execute(
                    select(OversightReview.human_verdict, func.count())
                    .where(*window, OversightReview.human_verdict.is_not(None))
                    .group_by(OversightReview.human_verdict)
                )
            )
            .tuples()
            .all()
        )
        sample.oversight = {
            "reviews": sum(counts.values()),
            "ok": counts.get("ok", 0),
            "concern": counts.get("concern", 0),
            "serious": counts.get("serious", 0),
            "people_agreed": humans.get("agreed", 0),
            "people_disagreed": humans.get("disagreed", 0),
        }
        disagreed = (
            (
                await session.execute(
                    select(OversightReview)
                    .where(*window, OversightReview.human_verdict == "disagreed")
                    .order_by(OversightReview.reviewed_at.desc())
                    .limit(ORACLE_ROWS)
                )
            )
            .scalars()
            .all()
        )
        missed = (
            (
                await session.execute(
                    select(OversightReview)
                    .join(Incident, Incident.id == OversightReview.incident_id)
                    .where(
                        *window,
                        OversightReview.verdict == "ok",
                        Incident.outcome.in_(BAD_OUTCOMES),
                    )
                    .order_by(OversightReview.reviewed_at.desc())
                    .limit(ORACLE_ROWS)
                )
            )
            .scalars()
            .all()
        )
        for label, rows in (
            ("a person disagreed", disagreed),
            ("called ok, incident ended badly", missed),
        ):
            for r in rows:
                sample.oversight_rows.append(
                    {
                        "review": str(r.id),
                        "why_listed": label,
                        "incident_ref": r.incident_ref,
                        "agent": r.agent,
                        "kind": r.decision_kind,
                        "verdict": r.verdict,
                        "reason": cut(r.reason, 250),
                        "person_note": cut(r.human_note, 250) or None,
                    }
                )

    # --- the review ---

    def messages(self, sample: Sample) -> list[Message]:
        payload = {
            "period": {
                "from": sample.period_start.isoformat(),
                "to": sample.period_end.isoformat(),
            },
            "closed_incidents_in_period": sample.closed_total,
            "sampled_incidents": sample.digests,
            "detect_dismissals_in_period": sample.dismissals_total,
            "detect_dismissals_sampled": sample.dismissals,
            "oversight": {**sample.oversight, "reviews_to_weigh": sample.oversight_rows},
        }
        return [
            Message.system(render("audit/system", max_findings=MAX_FINDINGS)),
            Message.data(
                "the sampled incidents, Detect's dismissals and Oversight's reviews",
                json.dumps(payload, indent=1, default=str),
            ),
        ]

    async def _review(self, sample: Sample) -> Completion | Unavailable | None:
        """The model's answer; None when there was nothing to review (so no call was made)."""
        if not sample.digests and not sample.dismissals and not sample.oversight.get("reviews"):
            return None
        llm = await self.gateway()
        return await llm.complete_structured(
            REVIEW_TASK,
            self.messages(sample),
            REVIEW_SCHEMA,
            timeout=float(settings.solution_budget_seconds),
            answer=True,
        )

    # --- storing ---

    async def _blocks(self, session: AsyncSession, incident_ids: list[uuid.UUID]) -> list[str]:
        if not incident_ids:
            return []
        rows = await session.scalars(
            select(AuditBlock.id)
            .where(
                AuditBlock.target_type == "incident",
                AuditBlock.target_id.in_([str(i) for i in incident_ids]),
                AuditBlock.event_type.in_(DECISION_BLOCKS),
            )
            .order_by(AuditBlock.sequence_number.desc())
            .limit(MAX_BLOCKS_PER_FINDING)
        )
        return [str(b) for b in rows]

    async def _store(
        self,
        session: AsyncSession,
        sample: Sample,
        outcome: Completion | Unavailable | None,
        request: AuditReviewRequest,
        started_at: datetime,
    ) -> AuditReport:
        now = self._now()
        stats = {
            "closed_incidents": sample.closed_total,
            "dismissals": sample.dismissals_total,
            "dismissals_sampled": len(sample.dismissals),
            "oversight": sample.oversight,
        }
        findings: list[dict[str, Any]] = []
        model: str | None = None
        reason: str | None = None
        if outcome is None:
            status = "complete"
            summary = (
                "Nothing closed, was dismissed or was reviewed in this period; nothing to review."
            )
        elif isinstance(outcome, Unavailable):
            status = "partial"
            reason = f"{outcome.reason}: {outcome.detail}"[:300]
            summary = (
                f"The Audit agent's model could not review this period ({outcome.reason}). "
                f"{len(sample.incidents)} closed incidents were sampled, but not reviewed; the "
                "next review covers this period again."
            )
        else:
            status = "complete"
            summary = _redactor.redact_text(str(outcome.value["summary"])).strip()
            findings = list(outcome.value["findings"])
            model = outcome.model
        report = AuditReport(
            id=uuid.uuid4(),
            period_start=sample.period_start,
            period_end=sample.period_end,
            created_at=now,
            sample_size=len(sample.incidents),
            findings_count=len(findings),
            summary=summary,
            status=status,
            trigger="manual" if request.requested_by else "schedule",
            requested_by=request.requested_by,
            model=model,
            reason=reason,
            stats=stats,
        )
        session.add(report)
        await session.flush()
        refs = sample.refs
        for seq, finding in enumerate(findings, start=1):
            ids = [refs[r] for r in finding["incident_refs"] if r in refs]
            session.add(
                AuditFinding(
                    report_id=report.id,
                    seq=seq,
                    severity=finding["severity"],
                    title=_redactor.redact_text(str(finding["title"]))[:200],
                    detail=_redactor.redact_text(str(finding["detail"])),
                    incident_ids=[str(i) for i in ids],
                    audit_block_ids=await self._blocks(session, ids),
                )
            )
        seq = 0
        for incident, digest in zip(sample.incidents, sample.digests, strict=True):
            seq += 1
            actions = " then ".join(
                ",".join(str(c) for c in (p["actions"] or [])) or str(p["kind"])
                for p in digest["plans"]
            )
            session.add(
                AuditReportItem(
                    report_id=report.id,
                    seq=seq,
                    kind="incident",
                    incident_id=incident.id,
                    ref=incident.incident_key,
                    outcome=incident.outcome,
                    note=cut(
                        f"{incident.rule_id} on {incident.entity}, {digest['minutes_open']} min; "
                        f"plans: {actions or 'none'}; closed: {incident.close_reason or '-'}",
                        400,
                    ),
                )
            )
        for dismissal in sample.dismissals:
            seq += 1
            session.add(
                AuditReportItem(
                    report_id=report.id,
                    seq=seq,
                    kind="dismissal",
                    ref=str(dismissal["candidate"])[:64],
                    outcome=str(dismissal.get("people_found") or "noise")[:64],
                    note=cut(f"{dismissal['entity']}: {dismissal['reasoning']}", 400),
                )
            )
        for row in sample.oversight_rows:
            seq += 1
            session.add(
                AuditReportItem(
                    report_id=report.id,
                    seq=seq,
                    kind="oversight_review",
                    incident_id=None,
                    ref=str(row["review"])[:64],
                    outcome=str(row["verdict"]),
                    note=cut(f"{row['why_listed']}: {row['reason']}", 400),
                )
            )
        await record_agent_run(
            session,
            AUDIT_AGENT,
            capability="audit_review",
            product=ALL,
            environment=ALL,
            workflow_id=activity_workflow_id("audit-review"),
            trigger="manual" if request.requested_by else "schedule",
            completed=status == "complete",
            outcome=status,
            started_at=started_at,
            ended_at=now,
            steps=[
                RunStep(
                    "review_sample",
                    int((now - started_at).total_seconds() * 1000),
                    input={"incidents": sample.closed_total, "sampled": len(sample.incidents)},
                    output={"findings": len(findings), "status": status},
                    rationale=summary,
                )
            ],
        )
        await AuditRepository(session).append_block(
            "AUDIT_REVIEW_REPORT",
            {
                "report_id": str(report.id),
                "period_start": sample.period_start.isoformat(),
                "period_end": sample.period_end.isoformat(),
                "sample_size": len(sample.incidents),
                "findings": len(findings),
                "status": status,
            },
            actor=AUDIT_ACTOR,
            target_type="audit_report",
            target_id=str(report.id),
            reason=(request.reason or summary)[:500],
        )
        return report
