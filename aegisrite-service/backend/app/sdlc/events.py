"""Receiving the SDLC Service's signed events (Aegis v2 Phase 6, `POST /api/v1/sdlc/events`).

The service delivers each event at least once and, for one work item, in order, retrying (30 s,
doubling, up to an hour) until it gets a 2xx; the event id is also the token's `jti`. So:

- **Duplicates.** An event id already in `sdlc_events` changes nothing and is acknowledged. The one
  exception is the signal to the incident's workflow, which must not be lost: if an earlier
  delivery stored the event but could not reach Core (`signal_state` `pending`), the duplicate
  sends it again.
- **Order.** The envelope has no sequence number; event ids are ULIDs, which sort by time, so the
  work item keeps the last event id it applied (`last_event_id`, and `last_event_seq` counts them).
  The service never delivers a later event before an earlier one is acknowledged, so an event
  *older* than the last one applied can only be a late copy: it is recorded as `stale` and
  acknowledged (refusing it would only make the service send it again for ever). Nothing is
  buffered, because nothing can arrive early. An event that does not fit the work item (it has
  ended, or the event cannot follow its status) is recorded as `ignored` the same way.
- **Step events.** A `step` event is a progress line of the agent loop (stage, step, tool,
  outcome, a short thought). It is stored (outcome `applied`) so `GET /incidents/{id}/code/steps`
  can show it, and does nothing else: it does not touch the work item, the timeline, the audit
  ledger, `last_event_id` or the workflow, and it is not subject to the order check (it carries
  no state to go stale).
- **What it does.** `app.sdlc.apply` changes the work item and the incident's timeline and the
  audit ledger say so; the notification poller turns questions, a pull request ready for review
  and failures into messages. A merge, a close without merging and a failure are also sent to the
  incident's workflow (app.sdlc.signals), after the transaction commits: Verify's log check after
  a merge, Planning again after the others.

The incident row is locked first and the work item second (the order every writer takes).
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.incident import Incident
from app.models.sdlc import SdlcEvent, SdlcWatch, SdlcWorkItem
from app.repositories.audit_repo import AuditRepository
from app.repositories.incident_event_repo import IncidentTimeline
from app.schemas.audit import AuditActor
from app.sdlc import apply as applying
from app.sdlc import watch as watching
from app.sdlc.repository import SdlcRepository
from app.sdlc.schemas import SdlcEventIn
from app.sdlc.signals import Signaller, signal_outcome
from app.sdlc.types import OUTCOME_ENDED, OUTCOME_MERGED, CodeFixOutcome, WatchRequest

logger = logging.getLogger(__name__)

SDLC_ACTOR = AuditActor.system("sdlc")

APPLIED = "applied"
STALE = "stale"
IGNORED = "ignored"
DUPLICATE = "duplicate"
UNMATCHED = "unmatched"

STEP_EVENT = "step"


class SignalUnavailableError(Exception):
    """The incident's workflow could not be told (Core is unreachable): answer 5xx so the
    service delivers the event again."""


@dataclass(frozen=True)
class ReceiveResult:
    outcome: str
    detail: str | None = None


@dataclass(frozen=True)
class _Pending:
    workflow_id: str
    # What the incident's workflow is told (a merge or an end), if anything.
    outcome: CodeFixOutcome | None = None
    # The Oversight watch to start (a `resolved` event), if any.
    watch: WatchRequest | None = None


def outcome_of(event: SdlcEventIn, item: SdlcWorkItem) -> CodeFixOutcome | None:
    """What the incident's workflow must be told, if anything: a merge, or an end without one.
    A work item a person cancelled is not sent back to Planning: they stopped it."""
    data: dict[str, Any] = event.data
    if event.type == "merged":
        return CodeFixOutcome(
            kind=OUTCOME_MERGED,
            work_item_id=event.work_item_id,
            event_id=event.event_id,
            pr_url=item.mr_url,
            by=str(data.get("merged_by") or "")[:128],
        )
    if event.type == "closed":
        environment_fixed = data.get("reason") == applying.ENVIRONMENT_RESOLVED
        return CodeFixOutcome(
            kind=OUTCOME_ENDED,
            work_item_id=event.work_item_id,
            event_id=event.event_id,
            reason=applying.ENVIRONMENT_RESOLVED if environment_fixed else "closed",
            pr_url=item.mr_url,
            by=str((data.get("by") if environment_fixed else data.get("closed_by")) or "")[:128],
        )
    if event.type == "not_reproducible":
        # The item ends here: the incident's workflow must not wait for a pull request.
        return CodeFixOutcome(
            kind=OUTCOME_ENDED,
            work_item_id=event.work_item_id,
            event_id=event.event_id,
            reason="not_reproducible",
            detail=str(data.get("reason") or "")[:1000],
            pr_url=item.mr_url,
        )
    reason = str(data.get("reason") or "stage_failed")
    if event.type == "failed" and reason != applying.CANCELLED_REASON:
        return CodeFixOutcome(
            kind=OUTCOME_ENDED,
            work_item_id=event.work_item_id,
            event_id=event.event_id,
            reason=reason,
            detail=str(data.get("detail") or "")[:1000],
            pr_url=item.mr_url,
        )
    return None


def _repeats_open_question(item: SdlcWorkItem, event: SdlcEventIn) -> bool:
    """Whether the event is a reminder (`reminder: true`) of the question the work item has open."""
    if event.type != "needs_info" or event.data.get("reminder") is not True:
        return False
    asked = item.open_question
    return asked is not None and asked.get("id") == str(event.data.get("question_id") or "")[:64]


class EventService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        signaller: Signaller = signal_outcome,
        watch_starter: watching.Starter = watching.start_watch,
    ) -> None:
        self._factory = session_factory
        self._signaller = signaller
        self._watch_starter = watch_starter

    async def receive(self, event: SdlcEventIn, *, now: datetime | None = None) -> ReceiveResult:
        """Record and apply one delivered event, then tell the workflow if it must be told.

        Raises:
            SignalUnavailableError: The event is stored, but Core could not be reached to tell the
                workflow. Deliver it again.
        """
        moment = now or datetime.now(UTC)
        async with self._factory() as session:
            result, pending = await self._record(session, event, moment)
            await session.commit()
        if pending is not None:
            await self._tell(event.event_id, pending)
        return result

    async def _record(
        self, session: AsyncSession, event: SdlcEventIn, now: datetime
    ) -> tuple[ReceiveResult, _Pending | None]:
        repo = SdlcRepository(session)
        found = await self._locate(session, event)
        if found is None:
            logger.warning(
                "SDLC event %s names no code fix of ours (approval %s)",
                event.event_id,
                event.client_reference.approval_id,
            )
            return ReceiveResult(UNMATCHED, "no code fix has this approval id"), None
        incident_id, item_id = found
        incident = await IncidentTimeline(session).lock(incident_id)
        item = await session.scalar(
            select(SdlcWorkItem)
            .where(SdlcWorkItem.id == item_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if incident is None or item is None:
            return ReceiveResult(UNMATCHED, "the code fix is gone"), None

        stored = await repo.get_event(event.event_id)
        if stored is not None:
            if stored.signal_state != "pending":
                return ReceiveResult(DUPLICATE), None
            if event.type == "resolved":
                # The watch row was committed with the event; only its start was lost.
                row = await session.scalar(
                    select(SdlcWatch).where(SdlcWatch.sdlc_work_item_id == item.id)
                )
                again_watch = watching.request_of(row) if row is not None else None
                return (
                    ReceiveResult(DUPLICATE),
                    _Pending(incident.workflow_id, watch=again_watch) if again_watch else None,
                )
            again = outcome_of(event, item)
            return (
                ReceiveResult(DUPLICATE),
                _Pending(incident.workflow_id, again) if again is not None else None,
            )

        mismatch = self._mismatch(item, event)
        if event.type == STEP_EVENT:
            # progress only: stored for the Code tab, applied to nothing
            result = ReceiveResult(IGNORED, mismatch) if mismatch else ReceiveResult(APPLIED)
            session.add(self._row(item, event, now, result, "none"))
            return result, None
        if mismatch is None and item.work_item_id is None:
            item.work_item_id = event.work_item_id
        if mismatch is not None:
            result = ReceiveResult(IGNORED, mismatch)
        elif item.last_event_id is not None and event.event_id <= item.last_event_id:
            result = ReceiveResult(
                STALE, f"older than the last event applied ({item.last_event_id})"
            )
        else:
            blocked = applying.why_not(item, event)
            result = ReceiveResult(IGNORED, blocked) if blocked else ReceiveResult(APPLIED)

        outcome = None
        watch_request: WatchRequest | None = None
        if result.outcome == APPLIED:
            recorded = await self._apply(session, incident, item, event, now)
            outcome = outcome_of(event, item)
            if event.type == "resolved":
                # Oversight's 7-day watch starts with the record of the fix.
                row = await watching.begin(session, incident, item, recorded, now)
                watch_request = watching.request_of(row)
        owed = outcome is not None or watch_request is not None
        session.add(self._row(item, event, now, result, "pending" if owed else "none"))
        pending = _Pending(incident.workflow_id, outcome, watch_request) if owed else None
        return result, pending

    @staticmethod
    def _row(
        item: SdlcWorkItem,
        event: SdlcEventIn,
        now: datetime,
        result: ReceiveResult,
        signal_state: str,
    ) -> SdlcEvent:
        return SdlcEvent(
            event_id=event.event_id,
            sdlc_work_item_id=item.id,
            type=event.type,
            round=event.round,
            occurred_at=event.occurred_at,
            received_at=now,
            payload=event.model_dump(mode="json"),
            outcome=result.outcome,
            outcome_detail=result.detail[:200] if result.detail else None,
            signal_state=signal_state,
        )

    @staticmethod
    async def _locate(
        session: AsyncSession, event: SdlcEventIn
    ) -> tuple[uuid.UUID, uuid.UUID] | None:
        try:
            approval_id = uuid.UUID(event.client_reference.approval_id)
        except ValueError:
            return None
        row = (
            await session.execute(
                select(SdlcWorkItem.incident_id, SdlcWorkItem.id).where(
                    SdlcWorkItem.approval_id == approval_id
                )
            )
        ).first()
        return (row[0], row[1]) if row is not None else None

    @staticmethod
    def _mismatch(item: SdlcWorkItem, event: SdlcEventIn) -> str | None:
        if event.client_reference.incident_id != str(item.incident_id):
            return "the event names another incident than the code fix it names"
        if item.work_item_id is not None and item.work_item_id != event.work_item_id:
            return "the event names another work item than the one sent for this approval"
        return None

    @staticmethod
    async def _apply(
        session: AsyncSession,
        incident: Incident,
        item: SdlcWorkItem,
        event: SdlcEventIn,
        now: datetime,
    ) -> dict[str, Any]:
        if _repeats_open_question(item, event):
            # A reminder of the question that is already open (story S7): the work item keeps the
            # question and the time it was first asked, and the timeline, the ledger and the
            # approver's notification are not repeated. The event still counts as applied.
            item.last_event_id = event.event_id
            item.last_event_seq += 1
            return {}
        data = applying.apply(item, event)
        item.last_event_id = event.event_id
        item.last_event_seq += 1
        entry = applying.TIMELINE_TYPE[event.type]
        data = {**data, "event_id": event.event_id}
        await IncidentTimeline(session).append(
            incident.id, entry, actor=SDLC_ACTOR, data=data, occurred_at=now
        )
        await AuditRepository(session).append_block(
            entry,
            {"incident_key": incident.incident_key, "approval_id": str(item.approval_id)} | data,
            actor=SDLC_ACTOR,
            target_type="incident",
            target_id=str(incident.id),
            reason=f"The SDLC Service reported {event.type}",
        )
        return data

    async def _tell(self, event_id: str, pending: _Pending) -> None:
        try:
            if pending.outcome is not None:
                await self._signaller(pending.workflow_id, pending.outcome)
            if pending.watch is not None:
                await self._watch_starter(pending.watch)
        except Exception as exc:
            logger.exception("SDLC event %s: the workflow could not be told", event_id)
            raise SignalUnavailableError from exc
        async with self._factory() as session:
            await session.execute(
                update(SdlcEvent).where(SdlcEvent.event_id == event_id).values(signal_state="sent")
            )
            await session.commit()
