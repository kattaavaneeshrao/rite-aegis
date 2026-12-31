"""Client for `GET /api/v1/sdlc/work-context/{incident_id}` (`getWorkContext` in the contract).

Signed like every call to Aegis (`iss` our service id, `aud` `aegis`, `jti`, `bh` of the empty body). The answer is
`backend/app/sdlc/schemas.py: WorkContext`: the incident, up to 100 redacted evidence lines, the accepted diagnosis,
the plan Planning made and the approval. Errors: 404 `not_found`, 409 `not_awaiting_code_fix`, 401 token codes,
503 `jwks_unavailable` / `store_unavailable`. Its content is customer data: it goes to the models only as quoted
context blocks (see `prompts.ContextBlock`).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import datetime
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError

from aegis_sdlc.ai.scaffold import ContextBlock
from aegis_sdlc.api.envelope import APIResponse
from aegis_sdlc.integrations.aegis.errors import WorkContextError
from aegis_sdlc.security.jws import make_token
from aegis_sdlc.security.keys import Signer

AEGIS_AUDIENCE = "aegis"
_TIMEOUT_S = 15.0
# the contract's `incident_id` pattern; anything else is not sent
_INCIDENT_ID = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")


class _Section(BaseModel):
    model_config = ConfigDict(extra="ignore")


class WorkContextIncident(_Section):
    """The incident, as the planner needs it."""

    id: str
    key: str
    title: str
    summary: str
    product: str
    environment: str
    entity: str
    rule_id: str
    priority: str
    status: str
    first_seen_at: datetime
    last_seen_at: datetime


class WorkContextDiagnosis(_Section):
    """The diagnosis Aegis accepted."""

    id: str
    version: int
    cause: str
    steps: list[str]
    risks: list[str]
    confidence: float | None = None


class WorkContextPlan(_Section):
    """Planning's answer for the incident."""

    id: str
    round: int
    plan_kind: Literal["code_change_needed"]
    code_change: str
    decided_at: datetime


class WorkContextApproval(_Section):
    """The approval of the code fix."""

    id: str
    state: str
    decided_by: str | None = None
    requested_by: str


class WorkContext(_Section):
    """What Aegis knows about the incident (the contract's `WorkContext`)."""

    incident: WorkContextIncident
    evidence: list[str] = []
    evidence_truncated: bool = False
    diagnosis: WorkContextDiagnosis | None = None
    plan: WorkContextPlan | None = None
    approval: WorkContextApproval | None = None


class WorkContextClient:
    """Fetches the work context.

    Args:
        base_url: Aegis base URL.
        signer: Our signing key.
        service_id: Our `iss`.
        audience: Aegis's id, the `aud` of our tokens (`SDLC_AEGIS_AUDIENCE`).
        http: Optional shared client.
    """

    def __init__(
        self,
        *,
        base_url: str,
        signer: Signer,
        service_id: str,
        audience: str = AEGIS_AUDIENCE,
        http: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._signer = signer
        self._service_id = service_id
        self._audience = audience
        self._http = http

    async def fetch(self, incident_id: str) -> WorkContext:
        """Return the incident's work context.

        Raises:
            WorkContextError: Not a valid incident id, a network error, a status other than 200 (the Aegis `code`
                is on the error) or an unexpected body.
        """
        if not _INCIDENT_ID.fullmatch(incident_id):
            raise WorkContextError("the incident id is not one Aegis accepts", code="bad_incident_id")
        token, _ = make_token(self._signer, iss=self._service_id, aud=self._audience, body=b"")
        url = f"{self._base_url}/api/v1/sdlc/work-context/{incident_id}"
        headers = {"Authorization": f"Bearer {token}"}
        try:
            if self._http is not None:
                response = await self._http.get(url, headers=headers, timeout=_TIMEOUT_S)
            else:
                async with httpx.AsyncClient(follow_redirects=False) as http:
                    response = await http.get(url, headers=headers, timeout=_TIMEOUT_S)
        except httpx.HTTPError as exc:
            raise WorkContextError(f"Aegis unreachable: {type(exc).__name__}", code="unreachable") from exc
        if response.status_code != httpx.codes.OK:
            code = ""
            try:
                error = APIResponse[None].model_validate_json(response.content).error
                code = error.code if error else ""
            except ValidationError:
                pass
            raise WorkContextError(
                f"Aegis answered HTTP {response.status_code} {code}".strip(), code, response.status_code
            )
        try:
            envelope = APIResponse[WorkContext].model_validate_json(response.content)
        except ValidationError as exc:
            raise WorkContextError("Aegis answered with an unexpected body", code="bad_reply") from exc
        if not envelope.success or envelope.data is None:
            raise WorkContextError("Aegis answered without data", code="bad_reply")
        return envelope.data


def context_blocks(context: WorkContext) -> Sequence[ContextBlock]:
    """The work context as quoted-data blocks, one per section that has content."""
    blocks = [ContextBlock("incident", context.incident.model_dump_json(indent=1))]
    if context.evidence:
        note = "\n(older lines were left out)" if context.evidence_truncated else ""
        blocks.append(ContextBlock("evidence", "\n".join(context.evidence) + note))
    if context.diagnosis is not None:
        blocks.append(ContextBlock("diagnosis", context.diagnosis.model_dump_json(indent=1)))
    if context.plan is not None:
        blocks.append(ContextBlock("approved_plan", context.plan.model_dump_json(indent=1)))
    return blocks
