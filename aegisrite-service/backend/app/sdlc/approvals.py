"""Approving or rejecting a code fix (Aegis v2 Phase 6).

An incident whose Planning answer is "a code change is needed" waits for people
(`AWAITING_CODE_FIX`). A person with an approver's role (APPROVAL_ROLES, decision G29) who signed
in recently approves the change, with a reason, or rejects it. The rule is the one for approving
an action (G30): not whoever caused the proposal, and not whoever raised the incident.

Approving, in one transaction with the incident locked: the work item row (`SUBMITTING`, with the
exact request the SDLC Service will get), the CODE_FIX_APPROVED timeline entry and the audit
ledger block that the service later asks about (`GET /api/v1/sdlc/approvals/{id}`). Committed
here; the caller then sends it (app.sdlc.submit). Rejecting writes the timeline entry and the ledger
block only: the incident stays open for people, as after rejecting an action plan (G28).
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from fastapi import status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import AppError
from app.models.decision import ActionDecision
from app.models.incident import Incident
from app.models.sdlc import SUBMITTING, SdlcWorkItem
from app.repositories.audit_repo import AuditRepository
from app.repositories.incident_event_repo import IncidentTimeline
from app.schemas.audit import AuditActor
from app.schemas.auth import CurrentUser
from app.sdlc.repository import SdlcRepository
from app.services import code_repository
from app.services.auth_audit import AuthAuditor
from app.services.code_repository import CodeRepository

AWAITING = "AWAITING_CODE_FIX"
PLANNING_REQUESTER = "system:aegis-planning"
_ACCEPTANCE_CHARS = 4000
_IDEMPOTENCY_PREFIX = "aegis:code-fix:"


@dataclass(frozen=True)
class Proposal:
    """Who caused the code-change proposal and who raised the incident."""

    decision: ActionDecision
    requested_by: str | None
    raised_by: str | None

    @property
    def requester(self) -> str:
        """The `requester` the service is told: a person who caused the proposal or raised the
        incident, else Planning itself."""
        return self.requested_by or self.raised_by or PLANNING_REQUESTER

    @property
    def barred(self) -> set[str]:
        return {name.lower() for name in (self.requested_by, self.raised_by) if name}


def acceptance_check(incident: Incident, decision: ActionDecision) -> str:
    """What the fix has to achieve, for the service's Planner and tests: the fault stops, and the
    change Planning described."""
    text = (
        f"The fault is fixed when rule {incident.rule_id} no longer fires on {incident.entity} in "
        f"{incident.environment}. The change Planning asked for: "
        f"{(decision.code_change or 'not described').strip()}"
    )
    return text[:_ACCEPTANCE_CHARS]


def work_item_request(
    incident: Incident,
    proposal: Proposal,
    *,
    approval_id: uuid.UUID,
    approver: str,
    repository: CodeRepository,
    diagnosis_id: uuid.UUID | None,
) -> dict[str, Any]:
    """The body of `POST /v1/work-items`: a small signed reference, not the incident itself (the
    service pulls the details from Aegis)."""
    return {
        "incident_id": str(incident.id),
        "diagnosis_id": str(diagnosis_id or proposal.decision.id),
        "plan_id": str(proposal.decision.id),
        "approval_id": str(approval_id),
        "approver": approver,
        "requester": proposal.requester,
        "repository": {
            "host": repository.provider,
            "owner": repository.owner,
            "name": repository.name,
        },
        "base_branch": repository.base_branch,
        "environment": incident.environment,
        "acceptance_check": acceptance_check(incident, proposal.decision),
    }


class CodeFixApprovalService:
    def __init__(self, session: AsyncSession, *, auditor: AuthAuditor | None = None) -> None:
        self.session = session
        self.auditor = auditor
        self.repo = SdlcRepository(session)

    async def approve(
        self, incident_id: uuid.UUID, *, user: CurrentUser, reason: str, path: str
    ) -> SdlcWorkItem:
        """Record the approval and the work item to send, and commit them. The caller sends it.

        Raises:
            AppError: 404 the incident is unknown; 409 it is not waiting for a code fix, the SDLC
                Service or the product's repository is not configured, or a code fix is already
                in progress; 403 `SELF_APPROVAL`.
        """
        incident, proposal = await self._open(incident_id, user=user, path=path)
        if not settings.sdlc_service_url:
            raise AppError(
                status_code=status.HTTP_409_CONFLICT,
                code="SDLC_NOT_CONFIGURED",
                message="The SDLC Service is not set up (SDLC_SERVICE_URL), so a code fix "
                "cannot be sent",
            )
        repository = await code_repository.resolve(
            self.session, incident.product, incident.environment
        )
        if repository is None:
            raise AppError(
                status_code=status.HTTP_409_CONFLICT,
                code="NO_REPOSITORY",
                message=f"No code repository is set for {incident.product} {incident.environment}: "
                "add it under Apps, Code repository, so a code fix can be sent",
            )
        approval_id, now = uuid.uuid4(), datetime.now(UTC)
        request = work_item_request(
            incident,
            proposal,
            approval_id=approval_id,
            approver=user.email,
            repository=repository,
            diagnosis_id=await self.repo.shown_solution_id(incident_id),
        )
        item = SdlcWorkItem(
            id=uuid.uuid4(),
            incident_id=incident_id,
            approval_id=approval_id,
            idempotency_key=f"{_IDEMPOTENCY_PREFIX}{approval_id}",
            status=SUBMITTING,
            round=1,
            approver=user.email,
            requester=proposal.requester,
            approval_reason=reason,
            repository=repository.full_name,
            base_branch=repository.base_branch,
            request=request,
            attempts=0,
            next_attempt_at=now,
        )
        self.session.add(item)
        data = {
            "approval_id": str(approval_id),
            "approver": user.email,
            "requester": proposal.requester,
            "repository": item.repository,
            "base_branch": item.base_branch,
            "plan_id": request["plan_id"],
            "code_change": proposal.decision.code_change,
            "reason": reason,
        }
        actor = AuditActor.user(user.email)
        await IncidentTimeline(self.session).append(
            incident_id, "CODE_FIX_APPROVED", actor=actor, data=data, occurred_at=now
        )
        await AuditRepository(self.session).append_block(
            "CODE_FIX_APPROVED",
            {"incident_key": incident.incident_key} | data,
            actor=actor,
            target_type="incident",
            target_id=str(incident_id),
            reason=reason,
        )
        try:
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise _in_progress() from exc
        return item

    async def reject(
        self, incident_id: uuid.UUID, *, user: CurrentUser, reason: str, path: str
    ) -> None:
        """Record that a person turned the code change down; the incident stays open for people."""
        incident, proposal = await self._open(incident_id, user=user, path=path)
        data = {
            "approver": user.email,
            "requester": proposal.requester,
            "plan_id": str(proposal.decision.id),
            "reason": reason,
        }
        actor = AuditActor.user(user.email)
        await IncidentTimeline(self.session).append(
            incident_id, "CODE_FIX_REJECTED", actor=actor, data=data
        )
        await AuditRepository(self.session).append_block(
            "CODE_FIX_REJECTED",
            {"incident_key": incident.incident_key} | data,
            actor=actor,
            target_type="incident",
            target_id=str(incident_id),
            reason=reason,
        )
        await self.session.commit()

    async def _open(
        self, incident_id: uuid.UUID, *, user: CurrentUser, path: str
    ) -> tuple[Incident, Proposal]:
        """The locked incident and its code-change proposal, once it is clear the person may
        decide on it."""
        incident = await IncidentTimeline(self.session).lock(incident_id)
        if incident is None:
            raise AppError(
                status_code=status.HTTP_404_NOT_FOUND,
                code="INCIDENT_NOT_FOUND",
                message=f"Incident with ID {incident_id} was not found",
            )
        decision = await self.repo.latest_code_change_decision(incident_id)
        if incident.status != AWAITING or decision is None:
            raise AppError(
                status_code=status.HTTP_409_CONFLICT,
                code="NOT_AWAITING_CODE_FIX",
                message=f"Incident {incident.incident_key} is not waiting for a code fix",
                details={"state": incident.status},
            )
        active = await self.repo.active_for_incident(incident_id)
        if active is not None:
            raise _in_progress(active)
        proposal = Proposal(
            decision=decision,
            requested_by=decision.requested_by,
            raised_by=await self.repo.raised_by(incident_id),
        )
        if user.email.lower() in proposal.barred:
            if self.auditor is not None:
                await self.auditor.access_denied(
                    AuditActor.user(user.email), path=path, code="SELF_APPROVAL"
                )
            why = (
                "You caused this proposal (you confirmed the incident or asked for this plan)"
                if user.email.lower() == (proposal.requested_by or "").lower()
                else "You raised this incident"
            )
            raise AppError(
                status_code=status.HTTP_403_FORBIDDEN,
                code="SELF_APPROVAL",
                message=f"{why}, so someone else must decide it",
            )
        return incident, proposal


def _in_progress(active: SdlcWorkItem | None = None) -> AppError:
    return AppError(
        status_code=status.HTTP_409_CONFLICT,
        code="CODE_FIX_IN_PROGRESS",
        message="A code fix is already in progress for this incident",
        details={"state": active.status} if active is not None else {},
    )
