import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from sqlalchemy import and_, case, desc, exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement

from app.models.action_run import ActionRun
from app.models.decision import ActionDecision
from app.models.fix_history import FixHistory
from app.models.incident import TERMINAL_STATES, Incident
from app.models.incident_event import IncidentEvent
from app.models.sdlc import WATCHING, SdlcWatch

# The rules whose incidents fold into a storm: U01 (unclassified anomaly) into U02 (the storm).
STORM_RULE = "U02"
MEMBER_RULE = "U01"
SERIES_HOURS = 24
_OCCURRENCE_EVENTS = ("DETECTED", "DETECTION_GROUPED")
# A storm absorbs the anomalies that built it up, which opened shortly before it did.
_STORM_LEAD = timedelta(minutes=30)

StateGroup = Literal["open", "suspected", "closed", "watching", "all"]

# Highest priority first (BRD 6.4).
_PRIORITY_ORDER = case(
    {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3}, value=Incident.priority, else_=4
)


@dataclass(frozen=True)
class IncidentFilters:
    """The list filters of BR-INC-02. `environment` applies only when scope is 'environment'."""

    product: str | None = None
    environment: str | None = None
    scope: Literal["environment", "all"] = "all"
    state: StateGroup = "all"
    priority: str | None = None
    tier: str | None = None
    rule_id: str | None = None
    # Who an incident no known fault explains was routed to (story 23).
    owner: str | None = None
    needs_review: bool = False


def _folded_into_a_storm(member: type[Incident]) -> ColumnElement[bool]:
    """True for an unclassified incident that overlaps a storm of the same product and
    environment (the storm's own span, widened by the lead before it opened)."""
    storm = aliased(Incident)
    return and_(
        member.rule_id == MEMBER_RULE,
        exists().where(
            storm.rule_id == STORM_RULE,
            storm.product == member.product,
            storm.environment == member.environment,
            member.first_seen_at <= storm.last_seen_at,
            member.last_seen_at >= storm.first_seen_at - _STORM_LEAD,
        ),
    )


class IncidentRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_by_id(self, incident_id: uuid.UUID) -> Incident | None:
        return await self.session.get(Incident, incident_id)

    async def list_incidents(
        self,
        filters: IncidentFilters,
        *,
        limit: int = 50,
        offset: int = 0,
        fold_storms: bool = False,
    ) -> list[tuple[Incident, bool, str | None, datetime | None]]:
        """Matching incidents, highest priority then newest first, each with whether its
        resolution record still needs categorising and the state of its latest Oversight
        watch (status and end), in the one query. With `fold_storms`, the unclassified
        incidents a storm of the same product and environment absorbed are left out; they come
        back through `storm_members`."""
        needs_review = (FixHistory.review_status == "needs_review").label("needs_review")
        # The newest watch of each incident: a fix that came back is watched again after the
        # next fix, so only the latest says where the incident stands.
        ranked = select(
            SdlcWatch.incident_id.label("incident_id"),
            SdlcWatch.status.label("status"),
            SdlcWatch.watch_until.label("watch_until"),
            func.row_number()
            .over(
                partition_by=SdlcWatch.incident_id,
                order_by=(desc(SdlcWatch.created_at), desc(SdlcWatch.id)),
            )
            .label("rn"),
        ).subquery()
        latest = select(ranked).where(ranked.c.rn == 1).subquery("latest_watch")
        stmt = (
            select(Incident, needs_review, latest.c.status, latest.c.watch_until)
            .outerjoin(FixHistory, FixHistory.incident_id == Incident.id)
            .outerjoin(latest, latest.c.incident_id == Incident.id)
            .order_by(_PRIORITY_ORDER, desc(Incident.first_seen_at))
        )
        if filters.product:
            stmt = stmt.where(Incident.product == filters.product.upper())
        if filters.scope == "environment" and filters.environment:
            stmt = stmt.where(Incident.environment == filters.environment.upper())
        if filters.state == "open":
            stmt = stmt.where(Incident.status.not_in(TERMINAL_STATES))
        elif filters.state == "suspected":
            stmt = stmt.where(Incident.status == "SUSPECTED")
        elif filters.state == "closed":
            stmt = stmt.where(Incident.status.in_(TERMINAL_STATES))
        elif filters.state == "watching":
            stmt = stmt.where(latest.c.status == WATCHING, Incident.status.not_in(TERMINAL_STATES))
        if filters.priority:
            stmt = stmt.where(Incident.priority == filters.priority.upper())
        if filters.tier:
            stmt = stmt.where(Incident.tier == filters.tier.lower())
        if filters.rule_id:
            stmt = stmt.where(Incident.rule_id == filters.rule_id.upper())
        if filters.owner:
            stmt = stmt.where(Incident.owner == filters.owner)
        if filters.needs_review:
            stmt = stmt.where(FixHistory.review_status == "needs_review")
        if fold_storms:
            stmt = stmt.where(~_folded_into_a_storm(Incident))
        rows = (await self.session.execute(stmt.limit(limit).offset(offset))).all()
        return [(row[0], bool(row[1]), row[2], row[3]) for row in rows]

    async def occurrence_series(
        self, incident_ids: list[uuid.UUID], *, now: datetime | None = None
    ) -> dict[uuid.UUID, list[int]]:
        """Per incident, how many times it was detected in each of the last 24 hours, oldest
        hour first (the last entry is the current hour), from its timeline in one query."""
        series = {i: [0] * SERIES_HOURS for i in incident_ids}
        if not incident_ids:
            return series
        end = (now or datetime.now(UTC)).replace(minute=0, second=0, microsecond=0) + timedelta(
            hours=1
        )
        start = end - timedelta(hours=SERIES_HOURS)
        bucket = func.date_trunc("hour", IncidentEvent.occurred_at).label("bucket")
        stmt = (
            select(IncidentEvent.incident_id, bucket, func.count())
            .where(
                IncidentEvent.incident_id.in_(incident_ids),
                IncidentEvent.type.in_(_OCCURRENCE_EVENTS),
                IncidentEvent.occurred_at >= start,
                IncidentEvent.occurred_at < end,
            )
            .group_by(IncidentEvent.incident_id, bucket)
        )
        for incident_id, hour, count in (await self.session.execute(stmt)).all():
            slot = int((hour - start).total_seconds() // 3600)
            if 0 <= slot < SERIES_HOURS:
                series[incident_id][slot] += int(count)
        return series

    async def storm_members(self, storm_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[Incident]]:
        """The incidents each storm absorbed, newest first, in one query."""
        found: dict[uuid.UUID, list[Incident]] = {i: [] for i in storm_ids}
        if not storm_ids:
            return found
        storm = aliased(Incident)
        stmt = (
            select(storm.id, Incident)
            .join(
                Incident,
                and_(
                    Incident.product == storm.product,
                    Incident.environment == storm.environment,
                    Incident.rule_id == MEMBER_RULE,
                    Incident.first_seen_at <= storm.last_seen_at,
                    Incident.last_seen_at >= storm.first_seen_at - _STORM_LEAD,
                ),
            )
            .where(storm.id.in_(storm_ids), storm.rule_id == STORM_RULE)
            .order_by(desc(Incident.last_seen_at))
        )
        for storm_id, member in (await self.session.execute(stmt)).all():
            found[storm_id].append(member)
        return found

    async def list_decisions(self, incident_id: uuid.UUID) -> list[ActionDecision]:
        stmt = (
            select(ActionDecision)
            .where(ActionDecision.incident_id == incident_id)
            .order_by(ActionDecision.decision_seq)
        )
        return list((await self.session.execute(stmt)).scalars().all())

    async def list_plans(self, incident_id: uuid.UUID) -> list[ActionDecision]:
        """Every proposal Planning made, by round, then in the order it was made."""
        stmt = (
            select(ActionDecision)
            .where(ActionDecision.incident_id == incident_id, ActionDecision.phase == "proposal")
            .order_by(ActionDecision.round, ActionDecision.decision_seq)
        )
        return list((await self.session.execute(stmt)).scalars().all())

    async def get_resolution(self, incident_id: uuid.UUID) -> FixHistory | None:
        stmt = select(FixHistory).where(FixHistory.incident_id == incident_id)
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def list_held(self) -> list[Incident]:
        """Held incidents, highest priority then oldest first: the order a release
        re-evaluates them in (BR-GOV-04)."""
        stmt = (
            select(Incident)
            .where(Incident.status == "HELD")
            .order_by(_PRIORITY_ORDER, Incident.first_seen_at)
        )
        return list((await self.session.execute(stmt)).scalars().all())

    async def list_actions(self, incident_id: uuid.UUID) -> list[ActionRun]:
        stmt = (
            select(ActionRun)
            .where(ActionRun.incident_id == incident_id)
            .order_by(ActionRun.attempt)
        )
        return list((await self.session.execute(stmt)).scalars().all())
