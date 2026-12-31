"""Adapter for Aegis: asks its ledger whether a person really approved the code fix.

The endpoint (`GET /api/v1/sdlc/approvals/{approval_id}`) is part of
`contracts/sdlc-service.v1.yaml`; Aegis builds it in Phase 6. Calls are signed with our key, with
`aud` set to `aegis` and `bh` the hash of the empty body.
"""

from __future__ import annotations

import hashlib
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ValidationError

from aegis_sdlc.api.envelope import APIResponse
from aegis_sdlc.integrations.clients.base import ApprovalCheck, ClientUnavailable
from aegis_sdlc.models.tables import WorkItem
from aegis_sdlc.security.jws import make_token
from aegis_sdlc.security.keys import Signer

AEGIS_AUDIENCE = "aegis"
_TIMEOUT_SECONDS = 10.0


class AegisApprovedRepository(BaseModel):
    """The repository the approval was given for."""

    host: str
    owner: str
    name: str


class AegisApprovalData(BaseModel):
    """The `data` of Aegis's approval answer."""

    # Who approved, then what was approved (the change the approval is bound to). The binding facts are required:
    # an answer without them is "unexpected", so the service retries and finally rejects the item as
    # `approval_unverifiable` rather than accepting an approval it cannot tie to the request.

    approval_id: str
    incident_id: str
    approver: str
    requester: str
    recorded_in_ledger: bool
    repository: AegisApprovedRepository
    base_branch: str
    plan_id: str
    diagnosis_id: str
    environment: str
    acceptance_check_sha256: str


def acceptance_check_digest(text: str) -> str:
    """The hex SHA-256 of the acceptance check's UTF-8 text: the form Aegis states what it approved in."""
    return hashlib.sha256(text.encode()).hexdigest()


class AegisAdapter:
    """Talks to Aegis over HTTP.

    Args:
        base_url: Aegis's base URL (`SDLC_AEGIS_BASE_URL`).
        signer: Our signing key.
        service_id: Our `iss`.
        audience: Aegis's id, the `aud` of our tokens (`SDLC_AEGIS_AUDIENCE`).
    """

    def __init__(
        self, *, base_url: str, signer: Signer, service_id: str, audience: str = AEGIS_AUDIENCE
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._signer = signer
        self._service_id = service_id
        self._audience = audience

    async def approval_recorded(self, item: WorkItem) -> ApprovalCheck:
        """Ask Aegis whether this approval is in its ledger and matches the work item.

        Raises:
            ClientUnavailable: On a network error, timeout, 5xx, any status other than 200 or 404,
                or a reply that is not the documented shape.
        """
        token, _ = make_token(self._signer, iss=self._service_id, aud=self._audience, body=b"")
        url = f"{self._base_url}/api/v1/sdlc/approvals/{quote(item.approval_id, safe='')}"
        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS, follow_redirects=False) as http:
                response = await http.get(url, headers={"Authorization": f"Bearer {token}"})
        except httpx.HTTPError as exc:
            raise ClientUnavailable(f"Aegis unreachable: {type(exc).__name__}") from exc
        if response.status_code == httpx.codes.NOT_FOUND:
            return ApprovalCheck(False, "Aegis has no such approval")
        if response.status_code != httpx.codes.OK:
            raise ClientUnavailable(f"Aegis answered HTTP {response.status_code}")
        try:
            envelope = APIResponse[AegisApprovalData].model_validate_json(response.content)
        except ValidationError as exc:
            raise ClientUnavailable("Aegis answered with an unexpected body") from exc
        data = envelope.data
        if data is None or not envelope.success:
            raise ClientUnavailable("Aegis answered without data")
        return _judge(item, data)


def _judge(item: WorkItem, data: AegisApprovalData) -> ApprovalCheck:
    if not data.recorded_in_ledger:
        return ApprovalCheck(False, "the approval is not recorded in the ledger")
    who = [
        name
        for name, ours, theirs in (
            ("approval_id", item.approval_id, data.approval_id),
            ("incident_id", item.incident_id, data.incident_id),
            ("approver", item.approver, data.approver),
            ("requester", item.requester, data.requester),
        )
        if ours != theirs
    ]
    if who:
        return ApprovalCheck(False, f"the recorded approval differs in: {', '.join(who)}")
    # what was approved: the change the work item asks for must be the one the person saw
    changed = [
        name
        for name, ours, theirs in (
            ("base_branch", item.base_branch, data.base_branch),
            ("plan_id", item.plan_id, data.plan_id),
            ("diagnosis_id", item.diagnosis_id, data.diagnosis_id),
            ("environment", item.environment or "", data.environment),
            (
                "acceptance_check",
                acceptance_check_digest(item.acceptance_check),
                data.acceptance_check_sha256,
            ),
        )
        if ours != theirs
    ]
    if f"{data.repository.owner}/{data.repository.name}".casefold() != item.repo_full_name.casefold():
        changed.append("repository")
    elif item.repo_host is not None and data.repository.host.casefold() != item.repo_host.casefold():
        changed.append("repository host")
    if changed:
        return ApprovalCheck(
            False,
            f"the approval was given for a different change; it differs in: {', '.join(changed)}",
            mismatch=True,
        )
    return ApprovalCheck(True, "approval recorded")
