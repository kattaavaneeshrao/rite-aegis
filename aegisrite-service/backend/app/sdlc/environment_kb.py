"""The knowledge-base entry for an environment issue an operator confirmed fixed.

Pre QA reproduced the problem and found the environment at fault (the `environment_issue` event:
summary, suggested fix, evidence). When a person confirms the fix, what was wrong and what put it
right is worth keeping: the entry goes to the knowledge base as a past fix (kb's `fix` kind), so
the agents find it the next time. A failure here never fails the confirmation: it is logged.
"""

import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from aegis_redaction import Redactor
from sqlalchemy.ext.asyncio import AsyncSession

from app.knowledge.admin import KnowledgeAdmin
from app.models.incident import Incident
from app.repositories.incident_event_repo import IncidentTimeline

logger = logging.getLogger(__name__)

RESOLUTION_TYPE = "manual"
OUTCOME = "verified"


def environment_fix_record(
    incident: Incident, issue: dict[str, Any], *, note: str, now: datetime
) -> dict[str, Any]:
    """The record as kb's `fix` kind takes it, from the `environment_issue` entry of the timeline
    and the operator's note (redacted: it is free text)."""
    redact = Redactor().redact_text
    cause = redact(str(issue.get("summary") or incident.summary))
    suggested = redact(str(issue.get("suggested_fix") or ""))
    resolution = f"Suggested fix: {suggested}" if suggested else "Fixed in the environment."
    if note.strip():
        resolution = f"{resolution}\nOperator's note: {redact(note.strip())}"
    minutes = max(int((now - incident.first_seen_at).total_seconds() // 60), 0)
    return {
        "fix_id": f"{incident.incident_key}-environment",
        "title": f"Environment issue: {incident.title}"[:255],
        "product": incident.product,
        "rule_id": incident.rule_id,
        "entity_id": incident.entity,
        "error_text": incident.summary,
        "root_cause": cause,
        "resolution": resolution,
        "resolution_type": RESOLUTION_TYPE,
        "verification_outcome": OUTCOME,
        "opened_at": incident.first_seen_at.isoformat(),
        "resolved_at": now.isoformat(),
        "time_to_fix_minutes": minutes,
    }


async def write_environment_entry(
    session: AsyncSession,
    knowledge: KnowledgeAdmin,
    incident_id: uuid.UUID,
    *,
    note: str,
) -> bool:
    """Write the entry; True when the knowledge base took it. Never raises."""
    try:
        incident = await session.get(Incident, incident_id)
        if incident is None:
            return False
        issue: dict[str, Any] = {}
        for event in await IncidentTimeline(session).list_for(incident_id):
            if event.type == "CODE_FIX_ENVIRONMENT_ISSUE":
                issue = dict(event.data)  # the latest one wins
        record = environment_fix_record(incident, issue, note=note, now=datetime.now(UTC))
        await knowledge.push_fix(incident.product_id, record)
    except Exception:
        logger.exception(
            "The environment issue of incident %s was not written to the knowledge base",
            incident_id,
        )
        return False
    return True
