"""Approving and rejecting actions (BRD 6.5, BR-APR-01 to 06).

The API checks what only it can know (the decider's role, recent sign-in and reason) and that
they neither requested the action nor raised the incident. It then sends the decision to the
approval's workflow, which alone records it, so the first decision wins (TRD 6.3). The API
waits a few seconds for the record to say who won.
"""

import asyncio
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from fastapi import status
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.core_client import get_core_client
from app.core.errors import AppError
from app.models.approval import Approval
from app.models.incident import Incident
from app.models.solution import IncidentSolution
from app.schemas.approval import ApprovalRead
from app.schemas.audit import AuditActor
from app.schemas.auth import CurrentUser
from app.services.auth_audit import AuthAuditor
from app.services.platform_rules import STORM, UNCLASSIFIED
from app.workflows.types import ApprovalDecision

# How long the API waits for the workflow to record a decision before answering 202.
SETTLE_SECONDS = 5.0
SETTLE_POLL_SECONDS = 0.2

Signaller = Callable[[str, ApprovalDecision], Awaitable[None]]


async def signal_decision(workflow_id: str, decision: ApprovalDecision) -> None:
    """Send a decision to an ApprovalWorkflow."""
    client = await get_core_client()
    await client.get_workflow_handle(workflow_id).signal("decision", decision)


@dataclass(frozen=True)
class Decided:
    approval: ApprovalRead
    # False when the workflow had not recorded the decision yet.
    settled: bool


def one_line(text: str, limit: int = 160) -> str:
    """The first sentence of a solution's cause, for a list."""
    first = re.split(r"(?<=[.!?])\s", text.strip(), maxsplit=1)[0]
    return first if len(first) <= limit else first[: limit - 1].rstrip() + "…"


def read(
    approval: Approval,
    incident: Incident | None = None,
    solution: IncidentSolution | None = None,
) -> ApprovalRead:
    data = ApprovalRead.model_validate(approval)
    if incident is None:
        return data
    return data.model_copy(
        update={
            "incident_key": incident.incident_key,
            "incident_title": incident.display_title or incident.title,
            "priority": incident.priority,
            "rule_id": None if incident.rule_id in (UNCLASSIFIED, STORM) else incident.rule_id,
            "solution_summary": one_line(solution.cause) if solution else None,
            "solution_source": solution.source if solution else None,
        }
    )


async def shown_solutions(
    session: AsyncSession, incident_ids: list[uuid.UUID]
) -> dict[uuid.UUID, IncidentSolution]:
    """Each incident's solution shown: its latest version not rejected (story 28)."""
    if not incident_ids:
        return {}
    rows = await session.execute(
        select(IncidentSolution)
        .where(IncidentSolution.incident_id.in_(incident_ids), IncidentSolution.rejected.is_(False))
        .order_by(IncidentSolution.incident_id, IncidentSolution.version)
    )
    return {row.incident_id: row for row in rows.scalars()}  # the last version wins


class ApprovalService:
    def __init__(
        self,
        session: AsyncSession,
        *,
        signaller: Signaller = signal_decision,
        auditor: AuthAuditor | None = None,
    ) -> None:
        self.session = session
        self.signaller = signaller
        self.auditor = auditor

    async def list_approvals(
        self,
        *,
        state: str | None,
        product: str | None = None,
        environment: str | None = None,
        priority: str | None = None,
        rule: str | None = None,
        limit: int = 100,
    ) -> list[ApprovalRead]:
        """Approvals with their incidents and the solution shown, oldest pending first,
        otherwise newest first. `rule` is a fault code, or `unclassified` for anomalies."""
        stmt = select(Approval, Incident).join(Incident, Incident.id == Approval.incident_id)
        if state:
            stmt = stmt.where(Approval.state == state)
        if product:
            stmt = stmt.where(Approval.product == product.upper())
        if environment:
            stmt = stmt.where(Approval.environment == environment.upper())
        if priority:
            stmt = stmt.where(Incident.priority == priority.upper())
        if rule:
            stmt = stmt.where(
                Incident.rule_id.in_((UNCLASSIFIED, STORM))
                if rule.lower() == "unclassified"
                else Incident.rule_id == rule.upper()
            )
        order = Approval.requested_at if state == "pending" else desc(Approval.requested_at)
        rows = (await self.session.execute(stmt.order_by(order).limit(limit))).all()
        solutions = await shown_solutions(self.session, [row[1].id for row in rows])
        return [read(row[0], row[1], solutions.get(row[1].id)) for row in rows]

    async def list_for_incident(self, incident_id: uuid.UUID) -> list[ApprovalRead]:
        stmt = (
            select(Approval)
            .where(Approval.incident_id == incident_id)
            .order_by(Approval.requested_at)
        )
        return [read(a) for a in (await self.session.execute(stmt)).scalars().all()]

    async def get(self, approval_id: uuid.UUID) -> ApprovalRead:
        approval = await self._approval(approval_id)
        incident = await self.session.get(Incident, approval.incident_id)
        solutions = await shown_solutions(self.session, [approval.incident_id])
        return read(approval, incident, solutions.get(approval.incident_id))

    async def decide(
        self,
        approval_id: uuid.UUID,
        *,
        approve: bool,
        reason: str,
        user: CurrentUser,
        path: str,
        instruction: str | None = None,
    ) -> Decided:
        approval = await self._approval(approval_id)
        if approval.state != "pending":
            raise self._already_decided(approval)
        # E-mail case doesn't make a different person (review E2E-04).
        me = user.email.lower()
        requester = (approval.requested_by or "").lower()
        if me in {requester, (approval.raised_by or "").lower()}:
            if self.auditor is not None:
                await self.auditor.access_denied(
                    AuditActor.user(user.email), path=path, code="SELF_APPROVAL"
                )
            # Say which (G30): whoever caused the proposal can't decide it.
            why = (
                "You caused this proposal (you confirmed the incident or asked for this plan)"
                if me == requester
                else "You raised this incident"
            )
            raise AppError(
                status_code=status.HTTP_403_FORBIDDEN,
                code="SELF_APPROVAL",
                message=f"{why}, so someone else must decide it",
            )
        try:
            await self.signaller(
                approval.workflow_id,
                ApprovalDecision(
                    approve=approve,
                    actor=user.email,
                    reason=reason.strip(),
                    instruction=(instruction or "").strip() if not approve else "",
                ),
            )
        except Exception as exc:
            raise AppError(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                code="CORE_UNAVAILABLE",
                message="The approval could not be reached; nothing was recorded. Try again.",
            ) from exc

        waited = 0.0
        while approval.state == "pending" and waited < SETTLE_SECONDS:
            await asyncio.sleep(SETTLE_POLL_SECONDS)
            waited += SETTLE_POLL_SECONDS
            await self.session.refresh(approval)
        incident = await self.session.get(Incident, approval.incident_id)
        if approval.state == "pending":
            return Decided(read(approval, incident), settled=False)
        expected = "approved" if approve else "rejected"
        if approval.state != expected or approval.decided_by != user.email:
            raise self._already_decided(approval)
        return Decided(read(approval, incident), settled=True)

    async def _approval(self, approval_id: uuid.UUID) -> Approval:
        approval = await self.session.get(Approval, approval_id)
        if approval is None:
            raise AppError(
                status_code=status.HTTP_404_NOT_FOUND,
                code="APPROVAL_NOT_FOUND",
                message=f"No approval {approval_id}",
            )
        return approval

    @staticmethod
    def _already_decided(approval: Approval) -> AppError:
        by = f" by {approval.decided_by}" if approval.decided_by else ""
        return AppError(
            status_code=status.HTTP_409_CONFLICT,
            code="ALREADY_DECIDED",
            message=f"This approval was already {approval.state}{by}",
            details={"state": approval.state, "decided_by": approval.decided_by},
        )
