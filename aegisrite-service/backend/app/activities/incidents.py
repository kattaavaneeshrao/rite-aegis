"""Activities that record an incident's life: create it, group repeats, close or resolve it.

Each runs in one transaction and is idempotent, because Core may run an activity again after
it committed (for example when a worker dies before reporting back).
"""

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import desc, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio import activity
from temporalio.exceptions import ApplicationError

from app.core.config import settings
from app.core.metrics import (
    DETECTION_TO_INCIDENT,
    DETECTIONS_RECEIVED,
    INCIDENTS_CLOSED,
    INCIDENTS_RAISED,
)
from app.models.action_run import ActionRun
from app.models.decision import ActionDecision
from app.models.fix_history import FixHistory
from app.models.incident import TERMINAL_STATES, Incident
from app.models.incident_event import IncidentEvent
from app.repositories.audit_repo import AuditRepository
from app.repositories.catalog_repo import CatalogRepository
from app.repositories.incident_event_repo import IncidentTimeline
from app.repositories.product_repo import ProductRepository
from app.schemas.audit import AuditActor
from app.services.platform_rules import UNKNOWN_FAULTS
from app.workflows import lifecycle
from app.workflows.types import (
    CloseIncidentRequest,
    ConfirmIncidentRequest,
    Detection,
    DiagnoseTimeoutRequest,
    IncidentRef,
    RepeatRequest,
    ResolveRequest,
    TakeManuallyRequest,
)

WORKFLOW_ACTOR = AuditActor.system("incident-workflow")
NO_NOTE = "No note was given"


def _actor(name: str, actor_type: str) -> AuditActor:
    return AuditActor(name=name, type="user" if actor_type == "user" else "system")


# Incident ids end in a running number across Aegis (migration 0080), padded to six digits.
NUMBER_DIGITS = 6


def incident_key(rule_code: str, opened: datetime, number: int) -> str:
    """`INC-<rule>-<YYYYMMDDHHMM>-<number>`: e.g. INC-U01-202611240520-000042, the 42nd
    incident Aegis has opened. Past 999999 the number just grows longer."""
    return f"INC-{rule_code}-{opened:%Y%m%d%H%M}-{number:0{NUMBER_DIGITS}d}"


async def next_incident_number(session: AsyncSession) -> int:
    """The next running number, from the database: never repeats, even for two incidents
    opened at the same moment (a refused one leaves a gap)."""
    return int((await session.execute(text("SELECT nextval('incident_number_seq')"))).scalar_one())


def _detection_data(detection: Detection) -> dict[str, Any]:
    """What a detection's timeline entry shows: the summary, how it was decided, and how many
    evidence lines came with it (the lines themselves are on the incident)."""
    data: dict[str, Any] = {
        "summary": detection.summary,
        "decided_by": detection.decided_by,
    }
    if detection.classification:
        data["classification"] = detection.classification
    if detection.candidate_ids:
        data["candidate_ids"] = detection.candidate_ids
    if detection.suspected:
        data["suspected"] = True
    if detection.storm:
        data["storm"] = True
    evidence = detection.diagnostic_pack.get("evidence")
    if isinstance(evidence, list):
        data["evidence_lines"] = len(evidence)
    probe = detection.diagnostic_pack.get("probe")
    if isinstance(probe, dict) and probe.get("name"):
        # A component that stopped answering: the timeline names it, never `map-...`.
        data["component_down"] = str(probe["name"])
    return data


def _title(rule_code: str, rule_name: str, detection: Detection) -> str:
    """`<known fault> on <entity>`; a component that stopped answering its probe is `<name> is
    down`. An unknown fault (U01, U02) has no name of its own to give, so its title is what was
    seen (the detection's summary) until Diagnose's cause replaces it on screen."""
    probe = detection.diagnostic_pack.get("probe")
    if isinstance(probe, dict) and probe.get("kind") == "component_down" and probe.get("name"):
        return f"{probe['name']} is down"[:255]
    if rule_code in UNKNOWN_FAULTS and detection.summary.strip():
        return " ".join(detection.summary.split())[:255]
    return f"{rule_name} on {detection.entity}"[:255]


def _down_title(detection: Detection) -> str | None:
    """`<name> is down` for a component that stopped answering its probe, else None."""
    probe = detection.diagnostic_pack.get("probe")
    if isinstance(probe, dict) and probe.get("kind") == "component_down" and probe.get("name"):
        return f"{probe['name']} is down"[:80]
    return None


def _not_recordable(message: str) -> ApplicationError:
    return ApplicationError(message, type="IncidentNotRecordable", non_retryable=True)


class IncidentActivities:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self.session_factory = session_factory

    @activity.defn(name="create_incident")
    async def create_incident(self, detection: Detection) -> IncidentRef:
        """Raise the incident for a new grouping key, with its first timeline entry and
        INCIDENT_DETECTED block. A detection already recorded raises nothing."""
        info = activity.info()
        async with self.session_factory() as session:
            timeline = IncidentTimeline(session)
            seen = await timeline.find_by_source_event_id(detection.event_id)
            if seen is not None:
                incident = await session.get(Incident, seen.incident_id)
                # A retry of this very activity after it committed: hand back the incident.
                if (
                    incident is not None
                    and incident.workflow_run_id == info.workflow_run_id
                    and incident.status not in TERMINAL_STATES
                ):
                    return IncidentRef(
                        incident_id=str(incident.id),
                        grouping_window_seconds=await self._window(session, incident),
                        suspected=incident.status == "SUSPECTED",
                        diagnose_seconds=settings.diagnose_seconds,
                    )
                DETECTIONS_RECEIVED.labels(
                    detection.product, detection.environment, detection.rule, "duplicate"
                ).inc()
                return IncidentRef(incident_id=None, grouping_window_seconds=0)

            environment = await ProductRepository(session).get_environment(
                detection.product, detection.environment
            )
            if environment is None:
                raise _not_recordable(
                    f"{detection.product}/{detection.environment} is not in the product registry"
                )
            rule = await CatalogRepository(session).get_rule(environment.product_id, detection.rule)
            if rule is None:
                raise _not_recordable(
                    f"Rule {detection.rule} is not in the {detection.product} pack"
                )

            occurred_at = datetime.fromisoformat(detection.occurred_at)
            now = datetime.now(UTC)
            incident = Incident(
                id=uuid.uuid4(),
                incident_key=incident_key(rule.code, now, await next_incident_number(session)),
                source_event_id=detection.event_id,
                rule_id=rule.code,
                product_id=environment.product_id,
                environment_id=environment.id,
                product=detection.product,
                environment=detection.environment,
                entity=detection.entity,
                grouping_key=lifecycle.grouping_key(
                    detection.product, detection.environment, rule.code, detection.entity
                ),
                title=_title(rule.code, rule.name, detection),
                # What the console shows: a component that is down keeps its own words, which
                # a diagnosis's cause never replaces (it is not about this one component).
                display_title=_down_title(detection),
                summary=detection.summary,
                # An impact-based priority (U01, G9) replaces the rule's default.
                priority=detection.priority or rule.default_priority,
                tier=rule.default_tier,
                status="SUSPECTED" if detection.suspected else "OPEN",
                outcome="pending",
                diagnostic_pack=detection.diagnostic_pack,
                detection_count=1,
                first_seen_at=occurred_at,
                last_seen_at=occurred_at,
                workflow_id=info.workflow_id,
                workflow_run_id=info.workflow_run_id,
                classification=detection.classification,
                confidence=detection.confidence,
                reasoning=detection.reasoning,
                decided_by=detection.decided_by,
            )
            session.add(incident)
            await session.flush()

            actor = _actor(detection.actor, detection.actor_type)
            await timeline.append(
                incident.id,
                "DETECTED",
                actor=actor,
                data=_detection_data(detection),
                occurred_at=occurred_at,
                source_event_id=detection.event_id,
            )
            await AuditRepository(session).append_block(
                "INCIDENT_DETECTED",
                {
                    "incident_key": incident.incident_key,
                    "rule_id": incident.rule_id,
                    "product": incident.product,
                    "environment": incident.environment,
                    "entity": incident.entity,
                    "priority": incident.priority,
                    "tier": incident.tier,
                    "summary": incident.summary,
                    "source_event_id": detection.event_id,
                    # How it was decided (G14: this block is the plan's INCIDENT_RAISED).
                    "decided_by": detection.decided_by,
                    "classification": detection.classification,
                    "confidence": detection.confidence,
                    "candidate_ids": detection.candidate_ids,
                    "suspected": detection.suspected,
                },
                actor=actor,
                target_type="incident",
                target_id=str(incident.id),
            )
            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise _not_recordable(
                    f"Another open incident already has grouping key {incident.grouping_key}"
                ) from exc

        INCIDENTS_RAISED.labels(incident.product, incident.environment, incident.rule_id).inc()
        DETECTIONS_RECEIVED.labels(
            incident.product, incident.environment, incident.rule_id, "new"
        ).inc()
        DETECTION_TO_INCIDENT.observe(max((now - occurred_at).total_seconds(), 0.0))
        return IncidentRef(
            incident_id=str(incident.id),
            grouping_window_seconds=rule.grouping_window_seconds,
            suspected=detection.suspected,
            diagnose_seconds=settings.diagnose_seconds,
        )

    @activity.defn(name="record_diagnose_timeout")
    async def record_diagnose_timeout(self, request: DiagnoseTimeoutRequest) -> bool:
        """Planning went ahead before Diagnose finished (Aegis v2 B3): DIAGNOSE_TIMED_OUT on the
        timeline, once per trigger. False when the incident has closed or it was noted already."""
        async with self.session_factory() as session:
            timeline = IncidentTimeline(session)
            incident = await timeline.lock(uuid.UUID(request.incident_id))
            if incident is None or incident.status in TERMINAL_STATES:
                return False
            noted = await session.scalar(
                select(IncidentEvent.id).where(
                    IncidentEvent.incident_id == incident.id,
                    IncidentEvent.type == "DIAGNOSE_TIMED_OUT",
                    IncidentEvent.data["trigger"].astext == request.trigger,
                )
            )
            if noted is not None:
                return False
            await timeline.append(
                incident.id,
                "DIAGNOSE_TIMED_OUT",
                actor=AuditActor.system("aegis-diagnose"),
                data={
                    "trigger": request.trigger,
                    "waited_seconds": request.waited_seconds,
                    "note": (
                        "Diagnose was not ready in time, so Planning went ahead with what it "
                        "had; the diagnosis is added when it is ready"
                    ),
                },
            )
            await session.commit()
        return True

    @activity.defn(name="record_repeat")
    async def record_repeat(self, request: RepeatRequest) -> bool:
        """Group a repeat detection into the open incident (BR-DET-03). Returns False for a
        detection already recorded, or when the incident has closed."""
        detection = request.detection
        async with self.session_factory() as session:
            timeline = IncidentTimeline(session)
            incident = await timeline.lock(uuid.UUID(request.incident_id))
            if incident is None or incident.status in TERMINAL_STATES:
                return False
            occurred_at = datetime.fromisoformat(detection.occurred_at)
            added = await timeline.append(
                incident.id,
                "DETECTION_GROUPED",
                actor=_actor(detection.actor, detection.actor_type),
                data=_detection_data(detection),
                occurred_at=occurred_at,
                source_event_id=detection.event_id,
            )
            if added:
                incident.detection_count += 1
                incident.last_seen_at = max(incident.last_seen_at, occurred_at)
            await session.commit()

        DETECTIONS_RECEIVED.labels(
            detection.product,
            detection.environment,
            detection.rule,
            "grouped" if added else "duplicate",
        ).inc()
        return added

    @activity.defn(name="confirm_incident")
    async def confirm_incident(self, request: ConfirmIncidentRequest) -> bool:
        """A person confirmed a Suspected incident: it becomes OPEN, and the workflow then asks
        for a proposal (story 11, G10). False when it isn't Suspected any more."""
        async with self.session_factory() as session:
            timeline = IncidentTimeline(session)
            incident = await timeline.lock(uuid.UUID(request.incident_id))
            if incident is None or incident.status != "SUSPECTED":
                return False
            now = datetime.now(UTC)
            actor = _actor(request.actor, request.actor_type)
            incident.status = "OPEN"
            await timeline.append(
                incident.id,
                "CONFIRMED",
                actor=actor,
                data={"reason": request.reason},
                occurred_at=now,
            )
            await AuditRepository(session).append_block(
                "INCIDENT_CONFIRMED",
                {
                    "incident_key": incident.incident_key,
                    "rule_id": incident.rule_id,
                    "confidence": incident.confidence,
                    "decided_by": incident.decided_by,
                },
                actor=actor,
                target_type="incident",
                target_id=str(incident.id),
                reason=request.reason,
            )
            await session.commit()
        return True

    @activity.defn(name="take_manually")
    async def take_manually(self, request: TakeManuallyRequest) -> bool:
        """A person takes the incident on to do by hand (story 29, G31): it is Open, in hand,
        until they press Done. False when it has closed meanwhile."""
        async with self.session_factory() as session:
            timeline = IncidentTimeline(session)
            incident = await timeline.lock(uuid.UUID(request.incident_id))
            if incident is None or incident.status in TERMINAL_STATES:
                return False
            if incident.outcome == "in_hand":
                return True
            actor = _actor(request.actor, request.actor_type)
            incident.status = "OPEN"
            incident.outcome = "in_hand"
            data = {"by": request.actor, "reason": request.reason}
            await timeline.append(incident.id, "MANUAL_TAKEN", actor=actor, data=data)
            await AuditRepository(session).append_block(
                "MANUAL_TAKEN",
                data,
                actor=actor,
                target_type="incident",
                target_id=str(incident.id),
                reason=request.reason,
            )
            await session.commit()
        return True

    @activity.defn(name="close_incident")
    async def close_incident(self, request: CloseIncidentRequest) -> None:
        """Close the incident and write its resolution record in one transaction (decision
        D5). Closing means no action was verified: nothing ran, the approval was rejected, or
        the action failed. So the record is flagged for people to categorise."""
        async with self.session_factory() as session:
            timeline = IncidentTimeline(session)
            incident = await timeline.lock(uuid.UUID(request.incident_id))
            if incident is None or incident.status in TERMINAL_STATES:
                return

            now = datetime.now(UTC)
            actor = _actor(request.actor, request.actor_type)
            incident.status = "CLOSED"
            incident.close_reason = request.close_reason
            incident.closed_at = now
            await timeline.append(
                incident.id,
                "CLOSED",
                actor=actor,
                data={
                    "close_reason": request.close_reason,
                    "reason": request.reason,
                    **(
                        {"recovered": True, "down_seconds": request.down_seconds}
                        if request.recovered
                        else {}
                    ),
                },
                occurred_at=now,
            )

            latest = (
                await session.execute(
                    select(ActionDecision)
                    .where(
                        ActionDecision.incident_id == incident.id,
                        ActionDecision.phase == "proposal",
                    )
                    .order_by(desc(ActionDecision.decision_seq))
                    .limit(1)
                )
            ).scalar_one_or_none()
            failed_run = (
                await session.execute(
                    select(ActionRun)
                    .where(ActionRun.incident_id == incident.id, ActionRun.status == "failed")
                    .order_by(desc(ActionRun.attempt))
                    .limit(1)
                )
            ).scalar_one_or_none()
            record = FixHistory(
                id=uuid.uuid4(),
                incident_id=incident.id,
                product=incident.product,
                environment=incident.environment,
                rule_code=incident.rule_id,
                entity=incident.entity,
                resolution_type="action" if failed_run else "none",
                action_code=(
                    failed_run.action_code if failed_run else latest.action_code if latest else None
                ),
                outcome="action_failed" if failed_run else "closed_no_action",
                verified=False,
                shadow=latest is not None and latest.outcome == "SHADOW",
                close_reason=request.close_reason,
                review_status="needs_review",
                opened_at=incident.first_seen_at,
                closed_at=now,
                time_to_close_seconds=max(int((now - incident.first_seen_at).total_seconds()), 0),
            )
            dismissed = request.close_reason == "dismissed"
            by_hand = request.close_reason == "manual_fix"
            # The record's check needs a note on these two. The API refuses a blank one; if one
            # got here anyway, the incident still closes rather than retrying for ever (S1-02).
            note = (request.reason or "").strip() or NO_NOTE
            if by_hand:
                # Done by hand (G31): categorised as fixed manually, in their words, so it is
                # eligible as fix knowledge (D5).
                record.resolution_type = "manual"
                record.outcome = "fixed_manually"
                record.category = "fixed_manually"
                record.category_note = note
                record.categorised_by = request.actor
                record.categorised_at = now
                record.review_status = "categorised"
            if dismissed:
                # A Suspected incident a person dismissed: the record says it was a false
                # positive, in their words (story 11, G10). Nothing is left to categorise.
                record.category = "false_positive"
                record.category_note = note
                record.categorised_by = request.actor
                record.categorised_at = now
                record.review_status = "categorised"
                record.outcome = "dismissed"
            if request.recovered:
                # The component answers its probe again: nothing is left for a person to
                # categorise (it cleared on its own).
                record.outcome = "recovered_on_its_own"
                record.category = "self_cleared"
                record.category_note = note
                record.categorised_by = request.actor
                record.categorised_at = now
                record.review_status = "categorised"
            session.add(record)
            await session.flush()
            await timeline.append(
                incident.id,
                "RESOLUTION_RECORDED",
                actor=WORKFLOW_ACTOR,
                data={"fix_history_id": str(record.id), "review_status": record.review_status},
                occurred_at=now,
            )

            audit = AuditRepository(session)
            await audit.append_block(
                "INCIDENT_CLOSED",
                {
                    "incident_key": incident.incident_key,
                    "close_reason": request.close_reason,
                    "detection_count": incident.detection_count,
                },
                actor=actor,
                target_type="incident",
                target_id=str(incident.id),
                reason=request.reason,
            )
            await audit.append_block(
                "RESOLUTION_RECORDED",
                {
                    "fix_history_id": str(record.id),
                    "resolution_type": record.resolution_type,
                    "action_code": record.action_code,
                    "shadow": record.shadow,
                    "review_status": record.review_status,
                },
                actor=WORKFLOW_ACTOR,
                target_type="incident",
                target_id=str(incident.id),
                reason=(
                    "Dismissed as a false positive"
                    if dismissed
                    else "The component answers again: recovered on its own"
                    if request.recovered
                    else f"Done by hand: {request.reason}"
                    if by_hand
                    else "The action failed, so the record needs categorising"
                    if failed_run
                    else "Nothing ran, so the record needs categorising"
                ),
            )
            if dismissed:
                await audit.append_block(
                    "SUSPECTED_DISMISSED",
                    {
                        "incident_key": incident.incident_key,
                        "rule_id": incident.rule_id,
                        "confidence": incident.confidence,
                        "decided_by": incident.decided_by,
                        "category": "false_positive",
                    },
                    actor=actor,
                    target_type="incident",
                    target_id=str(incident.id),
                    reason=request.reason,
                )
            await session.commit()

        INCIDENTS_CLOSED.labels(incident.product, incident.environment, request.close_reason).inc()

    @activity.defn(name="resolve_incident")
    async def resolve_incident(self, request: ResolveRequest) -> None:
        """Resolve the incident after its action ran and was verified, with a resolution record
        that is eligible as fix knowledge (Architecture 4.5). One transaction; idempotent."""
        async with self.session_factory() as session:
            timeline = IncidentTimeline(session)
            incident = await timeline.lock(uuid.UUID(request.incident_id))
            if incident is None or incident.status in TERMINAL_STATES:
                return
            run = await session.get(ActionRun, uuid.UUID(request.action_run_id))
            if run is None or run.status != "succeeded":
                raise _not_recordable(f"Action run {request.action_run_id} did not succeed")

            now = datetime.now(UTC)
            incident.status = "RESOLVED"
            incident.outcome = "ran_verified"
            incident.close_reason = "action_verified"
            incident.closed_at = now
            summary = {
                "action_run_id": str(run.id),
                "action_code": run.action_code,
                "execution_id": run.execution_id,
                "approval_id": str(run.approval_id) if run.approval_id else None,
            }
            await timeline.append(
                incident.id, "RESOLVED", actor=WORKFLOW_ACTOR, data=summary, occurred_at=now
            )
            record = FixHistory(
                id=uuid.uuid4(),
                incident_id=incident.id,
                product=incident.product,
                environment=incident.environment,
                rule_code=incident.rule_id,
                entity=incident.entity,
                resolution_type="action",
                action_code=run.action_code,
                outcome="action_verified",
                verified=True,
                shadow=False,
                close_reason="action_verified",
                review_status="not_required",
                opened_at=incident.first_seen_at,
                closed_at=now,
                time_to_close_seconds=max(int((now - incident.first_seen_at).total_seconds()), 0),
            )
            session.add(record)
            await session.flush()
            await timeline.append(
                incident.id,
                "RESOLUTION_RECORDED",
                actor=WORKFLOW_ACTOR,
                data={"fix_history_id": str(record.id), "review_status": record.review_status},
                occurred_at=now,
            )
            audit = AuditRepository(session)
            await audit.append_block(
                "INCIDENT_RESOLVED",
                {"incident_key": incident.incident_key, **summary},
                actor=WORKFLOW_ACTOR,
                target_type="incident",
                target_id=str(incident.id),
                reason=f"{run.action_code} ran and the product reported success",
            )
            await audit.append_block(
                "RESOLUTION_RECORDED",
                {
                    "fix_history_id": str(record.id),
                    "resolution_type": record.resolution_type,
                    "action_code": record.action_code,
                    "verified": True,
                    "review_status": record.review_status,
                },
                actor=WORKFLOW_ACTOR,
                target_type="incident",
                target_id=str(incident.id),
                reason="The action was verified, so the record is fix knowledge",
            )
            await session.commit()

        INCIDENTS_CLOSED.labels(incident.product, incident.environment, "action_verified").inc()

    @staticmethod
    async def _window(session: AsyncSession, incident: Incident) -> int:
        rule = await CatalogRepository(session).get_rule(incident.product_id, incident.rule_id)
        if rule is None:
            raise _not_recordable(f"Rule {incident.rule_id} is no longer in the catalog")
        return rule.grouping_window_seconds
