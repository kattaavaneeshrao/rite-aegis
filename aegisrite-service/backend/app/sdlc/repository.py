"""Reads and writes of the SDLC integration: the service's calls (an agent's pauses, an
incident with what the planner reads) and the code-fix hand-off. Services decide; this queries."""

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent import Agent, AgentControl
from app.models.approval import Approval
from app.models.audit import AuditBlock
from app.models.decision import ActionDecision
from app.models.incident import Incident
from app.models.incident_event import IncidentEvent
from app.models.sdlc import ACTIVE_STATUSES, SUBMITTING, SdlcEvent, SdlcWatch, SdlcWorkItem
from app.models.solution import IncidentSolution

APPROVED_LEDGER_EVENT = "CODE_FIX_APPROVED"

CODE_CHANGE_NEEDED = "code_change_needed"


@dataclass(frozen=True)
class IncidentScope:
    """The incident a model call is for: its id and the product and environment it is in."""

    id: uuid.UUID
    product_id: uuid.UUID
    environment_id: uuid.UUID
    product: str
    environment: str


class SdlcRepository:
    """Queries only; the service decides what they mean."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def incident_by_ref(self, ref: str) -> Incident | None:
        """The incident whose key, or UUID, is `ref`."""
        try:
            as_uuid = uuid.UUID(ref)
        except ValueError:
            as_uuid = None
        condition = Incident.incident_key == ref
        if as_uuid is not None:
            condition = or_(condition, Incident.id == as_uuid)
        return (await self.session.execute(select(Incident).where(condition))).scalars().first()

    async def incident_scope(self, ref: str) -> IncidentScope | None:
        """Where the incident is, for pauses and the run's record; None if there is no incident."""
        incident = await self.incident_by_ref(ref)
        if incident is None:
            return None
        return IncidentScope(
            id=incident.id,
            product_id=incident.product_id,
            environment_id=incident.environment_id,
            product=incident.product,
            environment=incident.environment,
        )

    async def agent_registered(self, agent_key: str) -> bool:
        """Whether the agent has a registry row (without one a run cannot be recorded)."""
        found = await self.session.scalar(select(Agent.id).where(Agent.key == agent_key).limit(1))
        return found is not None

    async def agent_paused(self, agent_key: str, scope: IncidentScope | None) -> bool:
        """Whether the agent is paused everywhere, or (with `scope`) in the incident's product or
        environment: the same scopes the decision gate reads."""
        product = (
            AgentControl.product_id.is_(None)
            if scope is None
            else or_(AgentControl.product_id.is_(None), AgentControl.product_id == scope.product_id)
        )
        environment = (
            AgentControl.environment_id.is_(None)
            if scope is None
            else or_(
                AgentControl.environment_id.is_(None),
                AgentControl.environment_id == scope.environment_id,
            )
        )
        found = await self.session.scalar(
            select(AgentControl.id)
            .join(Agent, Agent.id == AgentControl.agent_id)
            .where(
                Agent.key == agent_key, AgentControl.paused.is_(True), and_(product, environment)
            )
            .limit(1)
        )
        return found is not None

    async def latest_diagnosis(self, incident_id: uuid.UUID) -> IncidentSolution | None:
        """The latest draft of the incident's solution that was not rejected."""
        return (
            await self.session.execute(
                select(IncidentSolution)
                .where(
                    IncidentSolution.incident_id == incident_id,
                    IncidentSolution.rejected.is_(False),
                )
                .order_by(IncidentSolution.version.desc())
                .limit(1)
            )
        ).scalar_one_or_none()

    async def latest_code_change(self, incident_id: uuid.UUID) -> ActionDecision | None:
        """Planning's latest proposal for the incident that said a code change is needed."""
        return (
            await self.session.execute(
                select(ActionDecision)
                .where(
                    ActionDecision.incident_id == incident_id,
                    ActionDecision.phase == "proposal",
                    ActionDecision.plan_kind == CODE_CHANGE_NEEDED,
                )
                .order_by(ActionDecision.decision_seq.desc())
                .limit(1)
            )
        ).scalar_one_or_none()

    async def code_fix_approval(self, incident_id: uuid.UUID) -> Approval | None:
        """The latest approval asked for on a proposal that said a code change is needed."""
        return (
            await self.session.execute(
                select(Approval)
                .join(ActionDecision, ActionDecision.id == Approval.decision_id)
                .where(
                    Approval.incident_id == incident_id,
                    ActionDecision.plan_kind == CODE_CHANGE_NEEDED,
                )
                .order_by(Approval.requested_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()

    # --- work items ---

    async def get(self, row_id: uuid.UUID, *, lock: bool = False) -> SdlcWorkItem | None:
        return await self.session.get(SdlcWorkItem, row_id, with_for_update=lock)

    async def by_approval_id(
        self, approval_id: uuid.UUID, *, lock: bool = False
    ) -> SdlcWorkItem | None:
        stmt = select(SdlcWorkItem).where(SdlcWorkItem.approval_id == approval_id)
        found: SdlcWorkItem | None = await self.session.scalar(
            stmt.with_for_update() if lock else stmt
        )
        return found

    async def by_work_item_id(
        self, work_item_id: str, *, lock: bool = False
    ) -> SdlcWorkItem | None:
        stmt = select(SdlcWorkItem).where(SdlcWorkItem.work_item_id == work_item_id)
        found: SdlcWorkItem | None = await self.session.scalar(
            stmt.with_for_update() if lock else stmt
        )
        return found

    async def latest_for_incident(self, incident_id: uuid.UUID) -> SdlcWorkItem | None:
        stmt = (
            select(SdlcWorkItem)
            .where(SdlcWorkItem.incident_id == incident_id)
            .order_by(SdlcWorkItem.created_at.desc())
            .limit(1)
        )
        found: SdlcWorkItem | None = await self.session.scalar(stmt)
        return found

    async def active_for_incident(self, incident_id: uuid.UUID) -> SdlcWorkItem | None:
        stmt = select(SdlcWorkItem).where(
            SdlcWorkItem.incident_id == incident_id, SdlcWorkItem.status.in_(ACTIVE_STATUSES)
        )
        found: SdlcWorkItem | None = await self.session.scalar(stmt)
        return found

    async def watch_of(self, item_id: uuid.UUID) -> SdlcWatch | None:
        """Oversight's watch of a work item's resolved fix, if one began."""
        found: SdlcWatch | None = await self.session.scalar(
            select(SdlcWatch).where(SdlcWatch.sdlc_work_item_id == item_id)
        )
        return found

    async def count_for_incident(self, incident_id: uuid.UUID) -> int:
        total = await self.session.scalar(
            select(func.count())
            .select_from(SdlcWorkItem)
            .where(SdlcWorkItem.incident_id == incident_id)
        )
        return int(total or 0)

    async def due_for_submit(self, now: datetime, limit: int) -> list[uuid.UUID]:
        """Work items to send (or send again): oldest due first."""
        rows = await self.session.scalars(
            select(SdlcWorkItem.id)
            .where(SdlcWorkItem.status == SUBMITTING, SdlcWorkItem.next_attempt_at <= now)
            .order_by(SdlcWorkItem.next_attempt_at)
            .limit(limit)
        )
        return list(rows)

    # --- events ---

    async def get_event(self, event_id: str) -> SdlcEvent | None:
        return await self.session.get(SdlcEvent, event_id)

    async def step_event_count(self, item_id: uuid.UUID) -> int:
        """How many `step` events are stored for the work item."""
        return int(
            await self.session.scalar(
                select(func.count())
                .select_from(SdlcEvent)
                .where(
                    SdlcEvent.sdlc_work_item_id == item_id,
                    SdlcEvent.type == "step",
                    SdlcEvent.outcome == "applied",
                )
            )
            or 0
        )

    async def step_events(self, item_id: uuid.UUID, *, after: int, limit: int) -> list[SdlcEvent]:
        """The stored `step` events of a work item, oldest first, skipping the first `after`."""
        rows = await self.session.scalars(
            select(SdlcEvent)
            .where(
                SdlcEvent.sdlc_work_item_id == item_id,
                SdlcEvent.type == "step",
                SdlcEvent.outcome == "applied",
            )
            .order_by(SdlcEvent.event_id)
            .offset(after)
            .limit(limit)
        )
        return list(rows)

    async def pending_signals(self, limit: int) -> list[SdlcEvent]:
        rows = await self.session.scalars(
            select(SdlcEvent)
            .where(SdlcEvent.signal_state == "pending")
            .order_by(SdlcEvent.event_id)
            .limit(limit)
        )
        return list(rows)

    # --- what the approval and the work item are made from ---

    async def latest_code_change_decision(self, incident_id: uuid.UUID) -> ActionDecision | None:
        """The proposal that said a code change is needed, if it is the incident's latest one:
        a later plan or "no plan" means the incident is no longer waiting for a code fix."""
        stmt = (
            select(ActionDecision)
            .where(ActionDecision.incident_id == incident_id, ActionDecision.phase == "proposal")
            .order_by(ActionDecision.decision_seq.desc())
            .limit(1)
        )
        latest: ActionDecision | None = await self.session.scalar(stmt)
        if latest is None or latest.plan_kind != "code_change_needed":
            return None
        return latest

    async def shown_solution_id(self, incident_id: uuid.UUID) -> uuid.UUID | None:
        stmt = (
            select(IncidentSolution.id)
            .where(
                IncidentSolution.incident_id == incident_id, IncidentSolution.rejected.is_(False)
            )
            .order_by(IncidentSolution.version.desc())
            .limit(1)
        )
        found: uuid.UUID | None = await self.session.scalar(stmt)
        return found

    async def raised_by(self, incident_id: uuid.UUID) -> str | None:
        """The person who raised the incident, if a person did (as for an action's approval)."""
        stmt = (
            select(IncidentEvent.actor, IncidentEvent.actor_type)
            .where(IncidentEvent.incident_id == incident_id, IncidentEvent.type == "DETECTED")
            .limit(1)
        )
        row = (await self.session.execute(stmt)).first()
        return row[0] if row is not None and row[1] == "user" else None

    async def approval_in_ledger(self, incident_id: uuid.UUID, approval_id: uuid.UUID) -> bool:
        """Whether the audit ledger has the block that recorded this approval."""
        stmt = select(AuditBlock.id).where(
            AuditBlock.event_type == APPROVED_LEDGER_EVENT,
            AuditBlock.target_type == "incident",
            AuditBlock.target_id == str(incident_id),
            AuditBlock.payload["approval_id"].as_string() == str(approval_id),
        )
        return (await self.session.scalar(stmt.limit(1))) is not None
