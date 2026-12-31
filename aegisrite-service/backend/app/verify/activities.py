"""Verify's activities, on the incident's task queue (Aegis v2 B6).

Each runs in one transaction (the model call outside it), writes its timeline entries and audit
blocks with the change, and is idempotent: Core may run an activity again after it committed.

- `start_verification`: the product reported the action worked. The incident goes to VERIFYING, a
  verification row opens with its quiet window, VERIFY_STARTED is on the timeline. Verify's pause
  switch does not stop this: it only delays the checks.
- `run_verification`: after the window, the checks (app.verify.checks) and what follows:
  passed (the workflow resolves the incident), failed once (back to OPEN: VERIFY_FAILED and
  VERIFY_RETRY, and Diagnose runs again with the failed attempt), failed again (FAILED, waiting
  for people: VERIFY_FAILED and VERIFY_GAVE_UP). A paused Verify agent runs nothing and says so.
- `cancel_verification`: the incident was closed or taken by a person while the window was open.
- `draft_fix_record`: after the incident is resolved, one model call (Verify's model) drafts the
  fix record, stored `pending` for a person; without a model it is drafted from the incident's own
  data and says so. It never fails the incident.
"""

import logging
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio import activity

from app.ai.gateway import LLMGateway
from app.ai.models import ModelGateways
from app.ai.usage import incident_usage
from app.core.agent_keys import VERIFY
from app.core.config import settings
from app.detection.activities import agent_paused
from app.integrations.secrets import secret_box
from app.models.action_run import ActionRun
from app.models.incident import TERMINAL_STATES, Incident
from app.models.incident_event import IncidentEvent
from app.models.verification import FixRecord, IncidentVerification
from app.repositories.audit_repo import AuditRepository
from app.repositories.incident_event_repo import IncidentTimeline
from app.schemas.audit import AuditActor
from app.services.agent_runs import RunStep, activity_workflow_id, record_agent_run
from app.verify import checks as verify_checks
from app.verify.fix_record import (
    OUTCOME,
    STUB_RESPONDERS,
    Draft,
    draft_with_model,
    fallback_draft,
    gather_facts,
)
from app.verify.types import (
    MAX_ATTEMPTS,
    NEXT_RESOLVED,
    NEXT_RETRY_DIAGNOSE,
    NEXT_WAITING_FOR_PEOPLE,
    STATE_PAUSED,
    CancelVerifyRequest,
    DraftFixRequest,
    StartVerifyRequest,
    VerifyRequest,
    VerifyResult,
    VerifyStarted,
)

logger = logging.getLogger(__name__)

VERIFY_AGENT = VERIFY
VERIFY_ACTOR = AuditActor.system("aegis-verify")


def _now() -> datetime:
    return datetime.now(UTC)


async def _last_seq(session: AsyncSession, incident_id: uuid.UUID) -> int:
    seq = await session.scalar(
        select(func.coalesce(func.max(IncidentEvent.seq), 0)).where(
            IncidentEvent.incident_id == incident_id
        )
    )
    return int(seq or 0)


@dataclass(frozen=True)
class Outcome:
    """What a finished verification means for the incident."""

    state: str
    next: str
    events: tuple[str, ...]
    reason: str


def outcome_of(passed: bool, attempt: int) -> Outcome:
    if passed:
        return Outcome(
            "verified",
            NEXT_RESOLVED,
            ("VERIFY_PASSED",),
            "Every check that had data passed, so the fix held",
        )
    if attempt < MAX_ATTEMPTS:
        return Outcome(
            "failed",
            NEXT_RETRY_DIAGNOSE,
            ("VERIFY_FAILED", "VERIFY_RETRY"),
            "The fault is still there: Diagnose looks again with what failed",
        )
    return Outcome(
        "failed",
        NEXT_WAITING_FOR_PEOPLE,
        ("VERIFY_FAILED", "VERIFY_GAVE_UP"),
        "The fix did not hold a second time, so people take over",
    )


class VerifyActivities:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        llm: LLMGateway | None = None,
    ) -> None:
        self.session_factory = session_factory
        self._llm = llm
        # Read through this activity's own sessions, not the process's engine.
        self._models = ModelGateways(session_factory, secret_box)

    async def gateway(self) -> LLMGateway:
        """The model an Admin linked to the Verify agent, read again as it changes (M-05)."""
        if self._llm is not None:
            return self._llm
        return await self._models.for_agent(VERIFY_AGENT, responders=STUB_RESPONDERS)

    # --- start ---

    @activity.defn(name="start_verification")
    async def start_verification(self, request: StartVerifyRequest) -> VerifyStarted:
        incident_id = uuid.UUID(request.incident_id)
        run_id = uuid.UUID(request.action_run_id) if request.action_run_id else None
        async with self.session_factory() as session:
            timeline = IncidentTimeline(session)
            incident = await timeline.lock(incident_id)
            if incident is None or incident.status in TERMINAL_STATES:
                return VerifyStarted(started=False)
            # What started it: an action run, or a merged code fix (Phase 6).
            started_by = (
                IncidentVerification.action_run_id == run_id
                if run_id is not None
                else IncidentVerification.work_item_id == request.work_item_id
            )
            existing = await session.scalar(
                select(IncidentVerification).where(
                    IncidentVerification.incident_id == incident_id, started_by
                )
            )
            if existing is not None:
                return VerifyStarted(
                    started=True,
                    verification_id=str(existing.id),
                    attempt=existing.attempt,
                    window_seconds=existing.window_seconds,
                )
            run = await session.get(ActionRun, run_id) if run_id is not None else None
            attempt = (
                await session.scalar(
                    select(func.count())
                    .select_from(IncidentVerification)
                    .where(IncidentVerification.incident_id == incident_id)
                )
                or 0
            ) + 1
            window = settings.verify_window_seconds
            now = _now()
            incident.status = "VERIFYING"
            data = {
                "attempt": attempt,
                "window_seconds": window,
                "ends_at": (now + timedelta(seconds=window)).isoformat(),
                "action_code": run.action_code if run else None,
                "reason": "The product reported the action worked; Verify re-checks over a quiet "
                "window before the incident is resolved"
                if run_id is not None
                else "The code fix was merged; Verify re-checks over a quiet window before the "
                "incident is resolved",
            }
            if request.work_item_id:
                data["work_item_id"] = request.work_item_id
            await timeline.append(incident_id, "VERIFY_STARTED", actor=VERIFY_ACTOR, data=data)
            verification = IncidentVerification(
                id=uuid.uuid4(),
                incident_id=incident_id,
                action_run_id=run_id,
                work_item_id=request.work_item_id or None,
                attempt=attempt,
                state="checking",
                window_seconds=window,
                started_at=now,
                ends_at=now + timedelta(seconds=window),
                start_seq=await _last_seq(session, incident_id),
                checks=[
                    c.to_dict()
                    for c in await verify_checks.pending_checks(
                        session, incident, window_seconds=window
                    )
                ],
            )
            session.add(verification)
            await AuditRepository(session).append_block(
                "VERIFY_STARTED",
                {"incident_key": incident.incident_key, "verification_id": str(verification.id)}
                | data,
                actor=VERIFY_ACTOR,
                target_type="incident",
                target_id=str(incident_id),
                reason=f"Verification attempt {attempt}: {data['reason']}"[:500],
            )
            await session.commit()
        return VerifyStarted(
            started=True,
            verification_id=str(verification.id),
            attempt=attempt,
            window_seconds=window,
        )

    # --- run the checks ---

    @activity.defn(name="run_verification")
    async def run_verification(self, request: VerifyRequest) -> VerifyResult:
        incident_id = uuid.UUID(request.incident_id)
        started_at = _now()
        started = time.monotonic()
        async with self.session_factory() as session:
            verification = await session.get(
                IncidentVerification, uuid.UUID(request.verification_id)
            )
            incident = await session.get(Incident, incident_id)
            if verification is None or incident is None:
                return VerifyResult(state="closed")
            if verification.state != "checking":
                return self._result_of(verification)
            if incident.status in TERMINAL_STATES:
                return VerifyResult(state="closed", attempt=verification.attempt)
            if await agent_paused(session, VERIFY_AGENT, incident.product, incident.environment):
                return VerifyResult(state=STATE_PAUSED, attempt=verification.attempt)

        async with self.session_factory() as session:
            timeline = IncidentTimeline(session)
            incident = await timeline.lock(incident_id)
            verification = await session.get(
                IncidentVerification, uuid.UUID(request.verification_id), with_for_update=True
            )
            if incident is None or verification is None:
                return VerifyResult(state="closed")
            if verification.state != "checking":
                return self._result_of(verification)
            if incident.status in TERMINAL_STATES:
                return VerifyResult(state="closed", attempt=verification.attempt)

            found = await verify_checks.run_checks(
                session,
                incident,
                start_seq=verification.start_seq,
                started_at=verification.started_at,
                window_seconds=verification.window_seconds,
            )
            verdict = outcome_of(verify_checks.passed(found), verification.attempt)
            now = _now()
            verification.state = verdict.state
            verification.next = verdict.next
            verification.finished_at = now
            verification.checks = [c.to_dict() for c in found]
            failed = verify_checks.failed_checks(found)
            summary = {
                "attempt": verification.attempt,
                "verification_id": str(verification.id),
                "window_seconds": verification.window_seconds,
                "checks": verification.checks,
                "next": verdict.next,
                "reason": verdict.reason,
            }
            failed_attempt: dict[str, Any] = {}
            if failed:
                run = (
                    await session.get(ActionRun, verification.action_run_id)
                    if verification.action_run_id
                    else None
                )
                failed_attempt = {
                    "attempt": verification.attempt,
                    "action_code": run.action_code if run else None,
                    "window_seconds": verification.window_seconds,
                    "failed_checks": [{"name": c.name, "detail": c.detail} for c in failed],
                }
            if verdict.next == NEXT_RETRY_DIAGNOSE:
                incident.status = "OPEN"
                incident.outcome = "pending"
            elif verdict.next == NEXT_WAITING_FOR_PEOPLE:
                incident.status = "FAILED"
                incident.outcome = "ran_failed"
            audit = AuditRepository(session)
            for event in verdict.events:
                await timeline.append(incident_id, event, actor=VERIFY_ACTOR, data=summary)
                await audit.append_block(
                    event,
                    {"incident_key": incident.incident_key} | summary,
                    actor=VERIFY_ACTOR,
                    target_type="incident",
                    target_id=str(incident_id),
                    reason=_event_reason(event, verdict, failed),
                )
            await record_agent_run(
                session,
                VERIFY_AGENT,
                capability="verify",
                product=incident.product,
                environment=incident.environment,
                workflow_id=activity_workflow_id(f"verify:{incident_id}"),
                trigger="action_succeeded",
                completed=True,
                outcome=verdict.state,
                started_at=started_at,
                incident_id=incident_id,
                steps=[
                    RunStep(
                        "checks",
                        int((time.monotonic() - started) * 1000),
                        input={"window_seconds": verification.window_seconds},
                        output=[c.to_dict() for c in found],
                        rationale=verdict.reason,
                    )
                ],
            )
            await session.commit()
        return VerifyResult(
            state=verdict.state,
            attempt=verification.attempt,
            next=verdict.next,
            failed_attempt=failed_attempt,
        )

    @staticmethod
    def _result_of(verification: IncidentVerification) -> VerifyResult:
        """The answer of a verification already finished (the activity ran again)."""
        failed = [c for c in verification.checks if c.get("status") == "failed"]
        return VerifyResult(
            state=verification.state,
            attempt=verification.attempt,
            next=verification.next or "",
            failed_attempt={
                "attempt": verification.attempt,
                "window_seconds": verification.window_seconds,
                "failed_checks": [
                    {"name": c.get("name"), "detail": c.get("detail")} for c in failed
                ],
            }
            if failed
            else {},
        )

    @activity.defn(name="cancel_verification")
    async def cancel_verification(self, request: CancelVerifyRequest) -> bool:
        async with self.session_factory() as session:
            verification = await session.get(
                IncidentVerification, uuid.UUID(request.verification_id), with_for_update=True
            )
            if verification is None or verification.state != "checking":
                return False
            verification.state = "cancelled"
            verification.finished_at = _now()
            await session.commit()
        return True

    # --- the fix record ---

    @activity.defn(name="draft_fix_record")
    async def draft_fix_record(self, request: DraftFixRequest) -> bool:
        """Draft the resolved incident's fix record. False when there is one already or the
        incident is not there."""
        incident_id = uuid.UUID(request.incident_id)
        started_at = _now()
        started = time.monotonic()
        async with self.session_factory() as session:
            incident = await session.get(Incident, incident_id)
            verification = await session.get(
                IncidentVerification, uuid.UUID(request.verification_id)
            )
            if incident is None or verification is None:
                return False
            if await session.scalar(
                select(FixRecord.id).where(FixRecord.incident_id == incident_id)
            ):
                return False
            facts = await gather_facts(session, incident, verification)
            paused = await agent_paused(
                session, VERIFY_AGENT, incident.product, incident.environment
            )

        draft: Draft | None = None
        why = "verify_paused" if paused else ""
        if not paused:
            with incident_usage(incident_id):
                draft, skipped = await draft_with_model(
                    await self.gateway(), facts, budget_seconds=settings.verify_model_seconds
                )
            why = skipped or ""
        if draft is None:
            draft = fallback_draft(facts, _reason_text(why))
        record_id = uuid.uuid4()
        async with self.session_factory() as session:
            timeline = IncidentTimeline(session)
            incident = await timeline.lock(incident_id)
            if incident is None:
                return False
            if await session.scalar(
                select(FixRecord.id).where(FixRecord.incident_id == incident_id)
            ):
                return False
            now = _now()
            session.add(
                FixRecord(
                    id=record_id,
                    incident_id=incident_id,
                    verification_id=uuid.UUID(request.verification_id),
                    incident_ref=incident.incident_key,
                    product=incident.product,
                    environment=incident.environment,
                    title=draft.title,
                    root_cause=draft.root_cause,
                    resolution=draft.resolution,
                    resolution_type=facts.resolution_type,
                    verification_outcome=OUTCOME,
                    actions=facts.action_lines,
                    evidence_summary=draft.evidence_summary,
                    drafted_by=draft.drafted_by,
                    drafted_note=(draft.note or "")[:300] or None,
                    drafted_at=now,
                    status="pending",
                    kb_pushed=False,
                )
            )
            data = {
                "fix_record_id": str(record_id),
                "title": draft.title,
                "drafted_by": draft.drafted_by,
                "note": draft.note,
                "actions": facts.action_lines,
                "reason": "A fix record waits for a person to approve it into the knowledge base",
            }
            await timeline.append(incident_id, "FIX_RECORD_DRAFTED", actor=VERIFY_ACTOR, data=data)
            await AuditRepository(session).append_block(
                "FIX_RECORD_DRAFTED",
                {"incident_key": incident.incident_key} | data,
                actor=VERIFY_ACTOR,
                target_type="incident",
                target_id=str(incident_id),
                reason=f"Fix record drafted by {draft.drafted_by}"[:500],
            )
            await record_agent_run(
                session,
                VERIFY_AGENT,
                capability="fix_record",
                product=incident.product,
                environment=incident.environment,
                workflow_id=activity_workflow_id(f"fix-record:{incident_id}"),
                trigger="verified",
                completed=draft.drafted_by == "verify",
                outcome=draft.drafted_by,
                started_at=started_at,
                incident_id=incident_id,
                steps=[
                    RunStep(
                        "model_draft" if draft.drafted_by == "verify" else "fallback_draft",
                        int((time.monotonic() - started) * 1000),
                        input={"actions": facts.action_lines, "checks": facts.checks},
                        output={"title": draft.title, "resolution": draft.resolution},
                        rationale=draft.reasoning or draft.note,
                    )
                ],
            )
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                return False
        return True


_REASONS = {
    "no_model": "no model is linked to the Verify agent",
    "model_down": "the Verify agent's model is down",
    "timeout": "the model did not answer in time",
    "invalid": "the model's answer could not be used",
    "invalid_output": "the model's answer could not be used",
    "bad_response": "the model's answer could not be read",
    "unreachable": "the model could not be reached",
    "error_status": "the model's server returned an error",
    "verify_paused": "the Verify agent is paused",
}


def _reason_text(why: str) -> str:
    return _REASONS.get(why, f"the model could not draft it ({why or 'unknown'})")


def _event_reason(event: str, verdict: Outcome, failed: list[verify_checks.Check]) -> str:
    if event in ("VERIFY_FAILED", "VERIFY_RETRY", "VERIFY_GAVE_UP"):
        what = "; ".join(c.detail for c in failed)
        return f"{verdict.reason}: {what}"[:500]
    return verdict.reason
