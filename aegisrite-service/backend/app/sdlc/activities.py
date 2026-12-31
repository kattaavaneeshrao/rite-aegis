"""The incident workflow's one SDLC activity (Aegis v2 Phase 6), on the incident's task queue.

`resolve_code_fix`: a person merged the pull request and Verify's log check passed, so the
incident is resolved. Like `resolve_incident` for an action, in one transaction and idempotent
(Core may run an activity again after it committed): the incident is RESOLVED (close reason
`code_fix_verified`), its resolution record says `code_fix`, and the timeline and the audit ledger
say so. The fix record Verify drafts afterwards (app.verify) names the pull request.
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio import activity
from temporalio.exceptions import ApplicationError

from app.activities.incidents import WORKFLOW_ACTOR
from app.core.metrics import INCIDENTS_CLOSED
from app.models.fix_history import FixHistory
from app.models.incident import TERMINAL_STATES
from app.models.sdlc import MERGED_STATUSES
from app.repositories.audit_repo import AuditRepository
from app.repositories.incident_event_repo import IncidentTimeline
from app.sdlc.repository import SdlcRepository
from app.sdlc.types import ResolveCodeFixRequest

CLOSE_REASON = "code_fix_verified"


class SdlcActivities:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self.session_factory = session_factory

    @activity.defn(name="resolve_code_fix")
    async def resolve_code_fix(self, request: ResolveCodeFixRequest) -> None:
        """Resolve the incident after its merged code fix was verified."""
        async with self.session_factory() as session:
            timeline = IncidentTimeline(session)
            incident = await timeline.lock(uuid.UUID(request.incident_id))
            if incident is None or incident.status in TERMINAL_STATES:
                return
            item = await SdlcRepository(session).by_work_item_id(request.work_item_id)
            if (
                item is None
                or item.status not in MERGED_STATUSES
                or item.incident_id != incident.id
            ):
                raise ApplicationError(
                    f"Work item {request.work_item_id} is not a merged code fix of this incident",
                    type="IncidentNotRecordable",
                    non_retryable=True,
                )
            now = datetime.now(UTC)
            incident.status = "RESOLVED"
            incident.outcome = "ran_verified"
            incident.close_reason = CLOSE_REASON
            incident.closed_at = now
            summary = {
                "work_item_id": request.work_item_id,
                "pr_url": item.mr_url,
                "approval_id": str(item.approval_id),
                "approver": item.approver,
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
                resolution_type="code_fix",
                action_code=None,
                outcome=CLOSE_REASON,
                verified=True,
                shadow=False,
                close_reason=CLOSE_REASON,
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
                reason="The code fix was merged and Verify's checks passed",
            )
            await audit.append_block(
                "RESOLUTION_RECORDED",
                {
                    "fix_history_id": str(record.id),
                    "resolution_type": record.resolution_type,
                    "verified": True,
                    "review_status": record.review_status,
                },
                actor=WORKFLOW_ACTOR,
                target_type="incident",
                target_id=str(incident.id),
                reason="The code fix was verified, so the record is fix knowledge",
            )
            await session.commit()
        INCIDENTS_CLOSED.labels(incident.product, incident.environment, CLOSE_REASON).inc()
