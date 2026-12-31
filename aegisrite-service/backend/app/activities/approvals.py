"""Activities of the ApprovalWorkflow: record a decision, escalate, expire, cancel.

Each changes the approval only while it is still pending, in one transaction with the
incident's timeline entry and the audit block, and returns how the approval stands. So the
first decision recorded wins, and a step that loses a race changes nothing (BR-APR-02).
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio import activity
from temporalio.exceptions import ApplicationError

from app.core.metrics import APPROVALS
from app.models.approval import Approval
from app.repositories.audit_repo import AuditRepository
from app.repositories.incident_event_repo import IncidentTimeline
from app.schemas.audit import AuditActor
from app.services.approval_integrity import ApprovalKeyUnavailableError, seal
from app.workflows.types import ApprovalOutcome, ApprovalStateChange, RecordDecisionRequest

APPROVAL_ACTOR = AuditActor.system("approval-workflow")


def outcome_of(approval: Approval) -> ApprovalOutcome:
    reasons = {
        "pending": "Waiting for a decision",
        "expired": "Nobody decided before the approval expired",
    }
    return ApprovalOutcome(
        state=approval.state,
        decided_by=approval.decided_by,
        reason=approval.decision_reason or reasons.get(approval.state, approval.state),
        instruction=approval.decision_instruction or "",
    )


class ApprovalActivities:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self.session_factory = session_factory

    @activity.defn(name="record_approval_decision")
    async def record_approval_decision(self, request: RecordDecisionRequest) -> ApprovalOutcome:
        decision = request.decision
        async with self.session_factory() as session:
            approval, timeline = await self._lock(session, request.approval_id)
            if approval.state != "pending":
                return outcome_of(approval)
            now = datetime.now(UTC)
            approval.state = "approved" if decision.approve else "rejected"
            approval.decided_by = decision.actor
            approval.decided_at = now
            approval.decision_reason = decision.reason
            instruction = decision.instruction.strip()[:1000]
            if not decision.approve and instruction:
                approval.decision_instruction = instruction
            try:
                seal(approval)
            except ApprovalKeyUnavailableError as exc:
                # Without the key nothing can be recorded as decided: the approval stays
                # pending (the transaction is not committed) and the activity is retried.
                raise ApplicationError(
                    f"The decision can't be sealed: {exc}", type="ApprovalKeyUnavailable"
                ) from exc
            actor = AuditActor.user(decision.actor)
            data = {
                "approval_id": str(approval.id),
                "decision": approval.state,
                "action_code": approval.action_code,
                "entity": approval.entity,
                "reason": decision.reason,
            }
            if approval.decision_instruction:
                data["instruction"] = approval.decision_instruction
            await timeline.append(
                approval.incident_id, "APPROVAL_DECIDED", actor=actor, data=data, occurred_at=now
            )
            await AuditRepository(session).append_block(
                "ACTION_APPROVED" if decision.approve else "ACTION_REJECTED",
                data,
                actor=actor,
                target_type="incident",
                target_id=str(approval.incident_id),
                reason=decision.reason,
            )
            await session.commit()
        APPROVALS.labels(approval.product, approval.environment, approval.state).inc()
        return outcome_of(approval)

    @activity.defn(name="escalate_approval")
    async def escalate_approval(self, approval_id: str) -> ApprovalOutcome:
        """Nobody has decided yet: flag it (decision E13). Teams messages arrive in P4."""
        async with self.session_factory() as session:
            approval, timeline = await self._lock(session, approval_id)
            if approval.state != "pending" or approval.escalated_at is not None:
                return outcome_of(approval)
            now = datetime.now(UTC)
            approval.escalated_at = now
            data = {"approval_id": str(approval.id), "expires_at": approval.expires_at.isoformat()}
            await timeline.append(
                approval.incident_id,
                "APPROVAL_ESCALATED",
                actor=APPROVAL_ACTOR,
                data=data,
                occurred_at=now,
            )
            await AuditRepository(session).append_block(
                "APPROVAL_ESCALATED",
                data,
                actor=APPROVAL_ACTOR,
                target_type="incident",
                target_id=str(approval.incident_id),
                reason="Nobody has decided yet; it needs attention",
            )
            await session.commit()
        return outcome_of(approval)

    @activity.defn(name="expire_approval")
    async def expire_approval(self, approval_id: str) -> ApprovalOutcome:
        return await self._end(
            approval_id,
            state="expired",
            event="APPROVAL_EXPIRED",
            reason="Nobody decided before the approval expired",
        )

    @activity.defn(name="cancel_approval")
    async def cancel_approval(self, request: ApprovalStateChange) -> ApprovalOutcome:
        return await self._end(
            request.approval_id,
            state="cancelled",
            event="APPROVAL_CANCELLED",
            reason=request.reason,
        )

    async def _end(
        self, approval_id: str, *, state: str, event: str, reason: str
    ) -> ApprovalOutcome:
        async with self.session_factory() as session:
            approval, timeline = await self._lock(session, approval_id)
            if approval.state != "pending":
                return outcome_of(approval)
            now = datetime.now(UTC)
            approval.state = state
            approval.decided_at = now
            approval.decision_reason = reason
            data = {"approval_id": str(approval.id), "reason": reason}
            await timeline.append(
                approval.incident_id, event, actor=APPROVAL_ACTOR, data=data, occurred_at=now
            )
            await AuditRepository(session).append_block(
                event,
                data,
                actor=APPROVAL_ACTOR,
                target_type="incident",
                target_id=str(approval.incident_id),
                reason=reason,
            )
            await session.commit()
        APPROVALS.labels(approval.product, approval.environment, state).inc()
        return outcome_of(approval)

    @staticmethod
    async def _lock(session: AsyncSession, approval_id: str) -> tuple[Approval, IncidentTimeline]:
        """Lock the incident (timeline entries are numbered under it), then the approval."""
        approval = await session.get(Approval, uuid.UUID(approval_id))
        if approval is None:
            raise ApplicationError(
                f"Approval {approval_id} does not exist", type="ApprovalMissing", non_retryable=True
            )
        timeline = IncidentTimeline(session)
        await timeline.lock(approval.incident_id)
        locked = (
            await session.execute(
                select(Approval)
                .where(Approval.id == approval.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        return locked, timeline
