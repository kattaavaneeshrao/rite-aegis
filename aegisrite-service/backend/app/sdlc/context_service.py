"""What the SDLC service reads about an incident before it plans (contracts/sdlc-service.v1.yaml).

Read-only, and only for an incident that is waiting for a code fix: in `AWAITING_CODE_FIX`, or with
an approved approval for a proposal that said a code change is needed. Every piece of free text
(evidence lines, the diagnosis, the code change Planning described) goes through the shared
redaction library first and is cut after, so a secret straddling a cut cannot leave half of itself
behind. The service redacts and screens it again on its side.
"""

import re
from typing import Any

from aegis_redaction import Redactor
from fastapi import status

from app.core.errors import AppError
from app.models.incident import Incident
from app.sdlc.repository import SdlcRepository
from app.sdlc.schemas import (
    WorkContext,
    WorkContextApproval,
    WorkContextDiagnosis,
    WorkContextIncident,
    WorkContextPlan,
)

AWAITING_CODE_FIX = "AWAITING_CODE_FIX"
MAX_EVIDENCE_LINES = 100
EVIDENCE_LINE_CHARS = 1000
_INCIDENT_REF = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")

_redactor = Redactor()


def _clean(text: str, limit: int | None = None) -> str:
    redacted = _redactor.redact_text(text)
    return redacted if limit is None else redacted[:limit]


def _evidence(pack: dict[str, Any] | None) -> tuple[list[str], bool]:
    """The latest evidence lines of the incident's diagnostic pack, redacted, and whether older
    ones were left out."""
    raw = (pack or {}).get("evidence") or []
    items = [item for item in raw if isinstance(item, dict)]
    lines = [
        _clean(
            f"{item.get('time', '-')} {item.get('level') or '-'} "
            f"{item.get('component') or '-'}: {item.get('line', '')}",
            EVIDENCE_LINE_CHARS,
        )
        for item in items[-MAX_EVIDENCE_LINES:]
    ]
    return lines, len(items) > MAX_EVIDENCE_LINES


class WorkContextService:
    """Builds the work context of one incident."""

    def __init__(self, repo: SdlcRepository) -> None:
        self._repo = repo

    async def get(self, ref: str) -> WorkContext:
        """The work context of the incident whose key or UUID is `ref`.

        Raises:
            AppError: 404 `not_found` (no such incident), 409 `not_awaiting_code_fix` (it is not
                waiting for a code fix and has no approved code-fix approval).
        """
        incident = await self._repo.incident_by_ref(ref) if _INCIDENT_REF.fullmatch(ref) else None
        if incident is None:
            raise AppError(
                status_code=status.HTTP_404_NOT_FOUND, code="not_found", message="No such incident"
            )
        approval = await self._repo.code_fix_approval(incident.id)
        if incident.status != AWAITING_CODE_FIX and (
            approval is None or approval.state != "approved"
        ):
            raise AppError(
                status_code=status.HTTP_409_CONFLICT,
                code="not_awaiting_code_fix",
                message="The incident is not waiting for a code fix",
            )
        diagnosis = await self._repo.latest_diagnosis(incident.id)
        plan = await self._repo.latest_code_change(incident.id)
        evidence, truncated = _evidence(incident.diagnostic_pack)
        return WorkContext(
            incident=_incident(incident),
            evidence=evidence,
            evidence_truncated=truncated,
            diagnosis=None
            if diagnosis is None
            else WorkContextDiagnosis(
                id=str(diagnosis.id),
                version=diagnosis.version,
                cause=_clean(diagnosis.cause),
                steps=[_clean(step) for step in diagnosis.steps],
                risks=[_clean(risk) for risk in diagnosis.risks],
                confidence=diagnosis.confidence,
            ),
            plan=None
            if plan is None
            else WorkContextPlan(
                id=str(plan.id),
                round=plan.round,
                plan_kind="code_change_needed",
                code_change=_clean(plan.code_change or ""),
                decided_at=plan.evaluated_at,
            ),
            approval=None
            if approval is None
            else WorkContextApproval(
                id=str(approval.id),
                state=approval.state,
                decided_by=approval.decided_by,
                requested_by=approval.requested_by,
            ),
        )


def _incident(incident: Incident) -> WorkContextIncident:
    return WorkContextIncident(
        id=str(incident.id),
        key=incident.incident_key,
        title=_clean(incident.title),
        summary=_clean(incident.summary),
        product=incident.product,
        environment=incident.environment,
        entity=incident.entity,
        rule_id=incident.rule_id,
        priority=incident.priority,
        status=incident.status,
        first_seen_at=incident.first_seen_at,
        last_seen_at=incident.last_seen_at,
    )
