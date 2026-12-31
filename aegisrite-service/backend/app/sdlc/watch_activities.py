"""Oversight's watch activities, on the system task queue (SDLC v5; see app.sdlc.watch).

- `check_oversight_watch`: one look for the error coming back since the fix was deployed: repeat
  detections grouped into the incident, and new incidents of the same application with the same
  grouping key or whose title or summary holds the error signature. The result is kept on the
  watch row, so the console shows it.
- `close_watched_incident`: nothing came back, so the incident is resolved (the same record as a
  verified code fix) and the watch is `closed`.
- `write_watch_knowledge`: the problem, cause, steps, fix, pull request and merge SHA, as a `fix`
  record in the knowledge base.
- `post_watch_closure`: tell the SDLC Service's ledger (`closed` or `reopened`).
- `end_watch_on_recurrence`: it came back. The watch ends `reopened`: the incident is put back
  where a person approves a new code fix (the old approval covered the old work item only). If an
  earlier watch of the incident was already reopened, the watch ends `flagged`: a person must look
  into it, and no further fix is invited.

Each is idempotent (Temporal may run an activity again after it committed). The knowledge and
ledger calls raise on failure so Temporal retries them; they never change the incident back.
"""

import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio import activity
from temporalio.exceptions import ApplicationError
from temporalio.service import RPCError, RPCStatusCode

from app.core.core_client import get_core_client
from app.knowledge.admin import KnowledgeAdmin, KnowledgeAdminError
from app.models.incident import TERMINAL_STATES, Incident
from app.models.incident_event import IncidentEvent
from app.models.sdlc import (
    WATCH_CLOSED,
    WATCH_FLAGGED,
    WATCH_REOPENED,
    WATCHING,
    SdlcWatch,
    SdlcWorkItem,
)
from app.repositories.audit_repo import AuditRepository
from app.repositories.incident_event_repo import IncidentTimeline
from app.sdlc.activities import SdlcActivities
from app.sdlc.client import SdlcClient, SdlcError
from app.sdlc.types import (
    ResolveCodeFixRequest,
    WatchCheck,
    WatchEnd,
    WatchRef,
)
from app.sdlc.watch import LEDGER_ACTOR, OVERSIGHT_ACTOR
from app.services.fault_suggestions import suggest_safely
from app.workflows.types import CloseRequest

logger = logging.getLogger(__name__)

AWAITING = "AWAITING_CODE_FIX"
_ERROR_CHARS = 300
_MAX_MATCHES = 5

# Tells an incident's workflow to end (its `close_requested` signal), once the incident is closed.
IncidentCloser = Callable[[str, CloseRequest], Awaitable[None]]


async def signal_incident_closed(workflow_id: str, request: CloseRequest) -> None:
    """The incident is resolved already, so the signal only lets its workflow end. A workflow
    that is gone is fine."""
    client = await get_core_client()
    try:
        await client.get_workflow_handle(workflow_id).signal("close_requested", request)
    except RPCError as exc:
        if exc.status != RPCStatusCode.NOT_FOUND:
            raise


def _short(text: str) -> str:
    return " ".join(text.split())[:_ERROR_CHARS]


class WatchActivities:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        client_factory: Callable[[], SdlcClient] = SdlcClient.from_settings,
        knowledge: KnowledgeAdmin | None = None,
        incident_closer: IncidentCloser = signal_incident_closed,
    ) -> None:
        self.session_factory = session_factory
        self._client_factory = client_factory
        self._knowledge = knowledge
        self._close_incident = incident_closer

    # --- the check ---

    @activity.defn(name="check_oversight_watch")
    async def check_oversight_watch(self, ref: WatchRef) -> WatchCheck:
        now = datetime.now(UTC)
        async with self.session_factory() as session:
            watch, incident = await self._load(session, ref, lock=True)
            if watch.status != WATCHING:
                return WatchCheck(recurred=False, summary=f"The watch has ended ({watch.status})")
            evidence = await self._recurrence(session, watch, incident)
            summary = (
                str(evidence["summary"])
                if evidence
                else "The error did not come back since the fix was deployed"
            )
            watch.checks_done += 1
            watch.last_check_at = now
            watch.last_check = {
                "recurred": bool(evidence),
                "summary": summary,
                **({"evidence": evidence} if evidence else {}),
            }
            await session.commit()
        return WatchCheck(recurred=bool(evidence), summary=summary)

    @staticmethod
    async def _recurrence(
        session: AsyncSession, watch: SdlcWatch, incident: Incident
    ) -> dict[str, Any] | None:
        since = watch.deployed_at or watch.started_at
        count, latest = (
            await session.execute(
                select(func.count(), func.max(IncidentEvent.occurred_at)).where(
                    IncidentEvent.incident_id == incident.id,
                    IncidentEvent.type == "DETECTION_GROUPED",
                    IncidentEvent.occurred_at > since,
                )
            )
        ).one()
        if count:
            return {
                "source": "repeat_detections",
                "count": int(count),
                "latest_at": latest.isoformat() if latest else None,
                "summary": f"The rule fired again on {incident.entity} {int(count)} time(s) "
                "since the fix was deployed",
            }
        match: Any = Incident.grouping_key == incident.grouping_key
        if watch.error_signature:
            needle = watch.error_signature.lower()
            match = or_(
                match,
                func.strpos(func.lower(Incident.title), needle) > 0,
                func.strpos(func.lower(Incident.summary), needle) > 0,
            )
        keys = list(
            (
                await session.execute(
                    select(Incident.incident_key)
                    .where(
                        Incident.product_id == incident.product_id,
                        Incident.id != incident.id,
                        Incident.first_seen_at > since,
                        match,
                    )
                    .order_by(Incident.first_seen_at)
                    .limit(_MAX_MATCHES)
                )
            ).scalars()
        )
        if keys:
            return {
                "source": "new_incident",
                "incident_keys": keys,
                "summary": "A new incident of the same error was raised since the fix was "
                f"deployed: {', '.join(keys)}",
            }
        return None

    # --- no recurrence: close ---

    @activity.defn(name="close_watched_incident")
    async def close_watched_incident(self, ref: WatchRef) -> bool:
        async with self.session_factory() as session:
            watch, incident = await self._load(session, ref)
            item = await session.get(SdlcWorkItem, watch.sdlc_work_item_id)
            work_item_id = item.work_item_id if item is not None else None
            workflow_id, incident_id, status = incident.workflow_id, incident.id, watch.status
        if status in (WATCH_REOPENED, WATCH_FLAGGED):
            return False
        if status == WATCHING:
            if work_item_id:
                await SdlcActivities(self.session_factory).resolve_code_fix(
                    ResolveCodeFixRequest(incident_id=str(incident_id), work_item_id=work_item_id)
                )
            await self._mark_closed(ref)
        # Let the incident's own workflow end; a failure here retries this activity.
        await self._close_incident(
            workflow_id,
            CloseRequest(
                actor=OVERSIGHT_ACTOR.name,
                actor_type="system",
                reason="Oversight's watch of the fix ended without a recurrence",
            ),
        )
        return True

    async def _mark_closed(self, ref: WatchRef) -> None:
        async with self.session_factory() as session:
            watch, incident = await self._load(session, ref, lock=True)
            if watch.status != WATCHING:
                return
            now = datetime.now(UTC)
            watch.status, watch.ended_at = WATCH_CLOSED, now
            data = {
                "watch_id": str(watch.id),
                "checks": watch.checks_done,
                "merge_sha": watch.merge_sha,
                "pr_url": watch.pr_url,
                "reason": "The error did not come back during the watch",
            }
            await IncidentTimeline(session).append(
                incident.id,
                "OVERSIGHT_WATCH_CLOSED",
                actor=OVERSIGHT_ACTOR,
                data=data,
                occurred_at=now,
            )
            await AuditRepository(session).append_block(
                "OVERSIGHT_WATCH_CLOSED",
                {"incident_key": incident.incident_key} | data,
                actor=OVERSIGHT_ACTOR,
                target_type="incident",
                target_id=str(incident.id),
                reason="Oversight watched the deployed fix and saw no recurrence",
            )
            await session.commit()

    @activity.defn(name="write_watch_knowledge")
    async def write_watch_knowledge(self, ref: WatchRef) -> bool:
        async with self.session_factory() as session:
            watch, incident = await self._load(session, ref)
            if watch.kb_written_at is not None:
                return True
            item = await session.get(SdlcWorkItem, watch.sdlc_work_item_id)
            record = knowledge_record(watch, incident, item)
            product_id = incident.product_id
        try:
            await (self._knowledge or KnowledgeAdmin()).push_fix(product_id, record)
        except KnowledgeAdminError as exc:
            await self._note_error(ref, str(exc))
            raise
        async with self.session_factory() as session:
            watch, _ = await self._load(session, ref, lock=True)
            watch.kb_written_at, watch.last_error = datetime.now(UTC), None
            await session.commit()
        # The watch closed with no recurrence: for an unknown fault, draft the known fault that
        # would recognise it next time, for a person to approve (never fails this activity).
        async with self.session_factory() as session:
            await suggest_safely(
                session,
                uuid.UUID(str(incident.id)),
                source="watch",
                resolution=record["resolution"],
            )
        return True

    @activity.defn(name="post_watch_closure")
    async def post_watch_closure(self, end: WatchEnd) -> bool:
        ref = WatchRef(watch_id=end.watch_id)
        async with self.session_factory() as session:
            watch, incident = await self._load(session, ref)
            if watch.ledger_notified_at is not None:
                return True
            item = await session.get(SdlcWorkItem, watch.sdlc_work_item_id)
            key = ledger_key(item, incident)
            note = closure_note(watch, end.status)
        status = "closed" if end.status == WATCH_CLOSED else "reopened"
        try:
            await self._client_factory().post_closure(
                key, status=status, by=LEDGER_ACTOR, note=note
            )
        except SdlcError as exc:
            await self._note_error(ref, f"{exc.code}: {exc.message}")
            if exc.retryable:
                raise
            raise ApplicationError(
                f"The SDLC Service refused the closure: {exc.code}",
                type="ClosureRefused",
                non_retryable=True,
            ) from exc
        async with self.session_factory() as session:
            watch, _ = await self._load(session, ref, lock=True)
            watch.ledger_notified_at, watch.last_error = datetime.now(UTC), None
            await session.commit()
        return True

    # --- recurrence: reopen, or flag ---

    @activity.defn(name="end_watch_on_recurrence")
    async def end_watch_on_recurrence(self, ref: WatchRef) -> WatchEnd:
        async with self.session_factory() as session:
            watch, incident = await self._load(session, ref, lock=True)
            if watch.status != WATCHING:
                return WatchEnd(watch_id=str(watch.id), status=watch.status)
            now = datetime.now(UTC)
            flagged = watch.earlier_reopens >= 1
            watch.status = WATCH_FLAGGED if flagged else WATCH_REOPENED
            watch.ended_at = now
            previous = incident.status
            if incident.status not in TERMINAL_STATES and incident.status != AWAITING:
                incident.status = AWAITING
            last = watch.last_check or {}
            data: dict[str, Any] = {
                "watch_id": str(watch.id),
                "evidence": last.get("evidence") or last.get("summary"),
                "summary": last.get("summary"),
                "merge_sha": watch.merge_sha,
                "pr_url": watch.pr_url,
                "incident_status": previous,
                "reopened_before": watch.earlier_reopens,
                "next_step": (
                    "A person must look into it: the fixes approved so far did not hold"
                    if flagged
                    else "A person approves a new code fix (the earlier approval covered the "
                    "earlier work item only)"
                ),
            }
            kind = "OVERSIGHT_WATCH_FLAGGED" if flagged else "OVERSIGHT_WATCH_REOPENED"
            await IncidentTimeline(session).append(
                incident.id, kind, actor=OVERSIGHT_ACTOR, data=data, occurred_at=now
            )
            await AuditRepository(session).append_block(
                kind,
                {"incident_key": incident.incident_key} | data,
                actor=OVERSIGHT_ACTOR,
                target_type="incident",
                target_id=str(incident.id),
                reason="The error came back during Oversight's watch of the deployed fix",
            )
            await session.commit()
            return WatchEnd(watch_id=str(watch.id), status=watch.status)

    # --- helpers ---

    async def _load(
        self, session: AsyncSession, ref: WatchRef, *, lock: bool = False
    ) -> tuple[SdlcWatch, Incident]:
        watch_id = uuid.UUID(ref.watch_id)
        incident_id = await session.scalar(
            select(SdlcWatch.incident_id).where(SdlcWatch.id == watch_id)
        )
        if incident_id is None:
            raise ApplicationError(
                f"Watch {ref.watch_id} does not exist", type="WatchNotFound", non_retryable=True
            )
        # Locked in the order every writer takes: the incident first.
        incident = await IncidentTimeline(session).lock(incident_id)
        stmt = select(SdlcWatch).where(SdlcWatch.id == watch_id)
        if lock:
            stmt = stmt.with_for_update()
        watch = await session.scalar(stmt.execution_options(populate_existing=True))
        if incident is None or watch is None:
            raise RuntimeError("the incident or its watch no longer exists")
        return watch, incident

    async def _note_error(self, ref: WatchRef, message: str) -> None:
        async with self.session_factory() as session:
            watch, _ = await self._load(session, ref, lock=True)
            watch.last_error = _short(message)
            await session.commit()


def ledger_key(item: SdlcWorkItem | None, incident: Incident) -> str:
    """The key the SDLC Service's ledgers hold this incident under: the `incident_id` Aegis sent
    when it submitted the work item (the incident's UUID), because that is what the service keys
    its audit and sub ledgers by. The incident key only when the request did not carry one."""
    sent = (item.request or {}).get("incident_id") if item is not None else None
    return str(sent) if isinstance(sent, str) and sent else incident.incident_key


def closure_note(watch: SdlcWatch, status: str) -> str:
    if status == WATCH_CLOSED:
        text = (
            f"Oversight watched the deployed fix for {watch.checks_done} check(s) and saw no "
            "recurrence; the incident is closed."
        )
    else:
        last = (watch.last_check or {}).get("summary") or "the error came back"
        text = f"Oversight reopened the incident: {last}."
    if watch.merge_sha:
        text += f" Merge {watch.merge_sha}."
    if watch.pr_url:
        text += f" {watch.pr_url}"
    return text[:1000]


def _first_text(source: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        value = source.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, list) and value:
            return "; ".join(str(v) for v in value[:8])
    return None


def knowledge_record(
    watch: SdlcWatch, incident: Incident, item: SdlcWorkItem | None
) -> dict[str, Any]:
    """The closed incident as kb's `fix` record: problem, cause, steps, fix, pull request, SHA."""
    summary: dict[str, Any] = dict(item.summary or {}) if item is not None else {}
    cause = (
        _first_text(summary, "root_cause", "cause", "diagnosis")
        or incident.reasoning
        or watch.evidence
        or f"The fault behind {incident.title}"
    )
    steps = _first_text(summary, "plan", "steps")
    change = _first_text(summary, "change_summary", "changes", "what_changed", "summary")
    parts = [f"Problem: {incident.title}. {incident.summary}".strip()]
    if steps:
        parts.append(f"Steps taken: {steps}")
    parts.append(f"Fix: {change or 'a code change, merged and deployed'}")
    if watch.pr_url:
        parts.append(f"Pull request: {watch.pr_url}")
    if watch.merge_sha:
        parts.append(f"Merge SHA: {watch.merge_sha}")
    if watch.evidence:
        parts.append(f"Post-deploy evidence: {watch.evidence}")
    parts.append(
        f"Oversight watched the deployed fix for {watch.checks_done} check(s) and the error did "
        "not come back."
    )
    ended = watch.ended_at or datetime.now(UTC)
    record: dict[str, Any] = {
        "fix_id": f"{incident.incident_key}:oversight-watch",
        "title": incident.title,
        "product": incident.product,
        "rule_id": incident.rule_id,
        "entity_id": incident.entity,
        "error_text": watch.error_signature or incident.summary,
        "root_cause": cause,
        "resolution": "\n".join(parts),
        "resolution_type": "code_fix",
        "verification_outcome": "verified",
        "opened_at": incident.first_seen_at.isoformat(),
        "resolved_at": ended.isoformat(),
        "time_to_fix_minutes": max(int((ended - incident.first_seen_at).total_seconds() // 60), 0),
    }
    if watch.pr_url:
        record["mr"] = watch.pr_url
    return record
