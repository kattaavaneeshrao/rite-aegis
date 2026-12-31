"""Calls the SDLC Service (contracts/sdlc-service.v1.yaml), signed with Aegis's action key.

One class for both uses: sending an approved code fix (`POST /v1/work-items`, with its
Idempotency-Key) and the console's proxy (reads of a work item's steps, questions and findings,
and an answer, a cancel or a request for changes). The console never holds SDLC credentials; this
is the only place a token is made.

Every failure is an `SdlcError`. `retryable` says whether trying again can help (the service
could not be reached or answered 5xx, 408 or 429); a refusal such as 401 or 422 will not change.
Nothing a response says beyond its documented `code` and `message` is kept.
"""

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

from app.core.config import settings
from app.executor.signing import Signer, SigningUnavailableError, load_signer
from app.sdlc.tokens import service_token

logger = logging.getLogger(__name__)

RETRYABLE_STATUSES = frozenset({408, 429})
_ERROR_CHARS = 300


class SdlcError(Exception):
    """A call to the SDLC Service failed. `code` is the service's own error code, if it sent one."""

    def __init__(self, *, status_code: int, code: str, message: str, retryable: bool) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.retryable = retryable


@dataclass(frozen=True)
class SdlcReply:
    """A successful answer: the HTTP status (202 stored, 200 already stored) and the envelope's
    `data`."""

    status_code: int
    data: Any


def canonical_body(value: dict[str, Any]) -> bytes:
    """The bytes of a JSON body, the same for the same content: sorted keys, no spaces."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def _short(text: str) -> str:
    return " ".join(text.split())[:_ERROR_CHARS]


def _refusal(response: httpx.Response) -> SdlcError:
    code, message = "sdlc_error", f"The SDLC Service answered HTTP {response.status_code}"
    try:
        envelope = response.json()
        error = envelope.get("error") if isinstance(envelope, dict) else None
        if isinstance(error, dict):
            code = _short(str(error.get("code") or code))
            message = _short(str(error.get("message") or message))
    except ValueError:
        pass
    server_side = response.status_code >= 500
    return SdlcError(
        status_code=response.status_code,
        code="sdlc_unavailable" if server_side else code,
        message=message,
        retryable=server_side or response.status_code in RETRYABLE_STATUSES,
    )


class SdlcClient:
    """Signed HTTP calls to the SDLC Service.

    Args:
        base_url: The service's base URL (`SDLC_SERVICE_URL`).
        client_id: Our `iss` (`SDLC_CLIENT_ID`).
        service_id: The service's `aud` (`SDLC_SERVICE_ID`).
        timeout: Seconds one call may take.
        signer: Makes the signing key when a call needs it; defaults to the action signing key.
        transport: Replaces the network (tests).
    """

    def __init__(
        self,
        *,
        base_url: str,
        client_id: str,
        service_id: str,
        timeout: float,
        signer: Callable[[], Signer] = load_signer,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._client_id = client_id
        self._service_id = service_id
        self._timeout = timeout
        self._signer = signer
        self._transport = transport

    # --- Oversight's watch (SDLC v5): the closure ledger, kept apart from the rest ---

    async def post_closure(
        self, incident_key: str, *, status: str, by: str, note: str
    ) -> SdlcReply:
        """`POST /v1/incidents/{incident_key}/closure`: tell the service's ledger that Oversight
        closed the incident (`status` `closed`) or reopened it (`reopened`)."""
        path = f"/v1/incidents/{quote(incident_key, safe='')}/closure"
        return await self.post(path, {"status": status, "by": by, "note": note})

    # --- end of the closure block ---

    @classmethod
    def from_settings(
        cls,
        *,
        signer: Callable[[], Signer] = load_signer,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> "SdlcClient":
        return cls(
            base_url=settings.sdlc_service_url,
            client_id=settings.sdlc_client_id,
            service_id=settings.sdlc_service_id,
            timeout=settings.sdlc_timeout_seconds,
            signer=signer,
            transport=transport,
        )

    @property
    def configured(self) -> bool:
        return bool(self._base_url)

    async def submit_work_item(self, body: bytes, idempotency_key: str) -> SdlcReply:
        """`POST /v1/work-items`. 202 means stored, 200 that the same key and body were stored
        before: both are success. 409 `idempotency_conflict` is not retryable."""
        return await self._call(
            "POST", "/v1/work-items", body=body, headers={"Idempotency-Key": idempotency_key}
        )

    async def get(self, path: str, params: dict[str, Any] | None = None) -> SdlcReply:
        return await self._call("GET", path, params=params)

    async def post(self, path: str, payload: dict[str, Any]) -> SdlcReply:
        return await self._call("POST", path, body=canonical_body(payload))

    async def _call(
        self,
        method: str,
        path: str,
        *,
        body: bytes = b"",
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> SdlcReply:
        if not self.configured:
            raise SdlcError(
                status_code=503,
                code="sdlc_not_configured",
                message="SDLC_SERVICE_URL is not set",
                retryable=False,
            )
        try:
            signed = service_token(
                self._signer(), issuer=self._client_id, audience=self._service_id, body=body
            )
        except SigningUnavailableError as exc:
            raise SdlcError(
                status_code=503,
                code="signing_unavailable",
                message=_short(str(exc)),
                retryable=True,
            ) from exc
        send = {"Authorization": f"Bearer {signed.token}", **(headers or {})}
        if body:
            send["Content-Type"] = "application/json"
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout, follow_redirects=False, transport=self._transport
            ) as http:
                response = await http.request(
                    method,
                    f"{self._base_url}{path}",
                    content=body or None,
                    params=params,
                    headers=send,
                )
        except httpx.HTTPError as exc:
            # Only the type: what the exception says may hold an address.
            raise SdlcError(
                status_code=503,
                code="sdlc_unavailable",
                message=f"The SDLC Service could not be reached ({type(exc).__name__})",
                retryable=True,
            ) from exc
        if not response.is_success:
            raise _refusal(response)
        try:
            envelope = response.json()
        except ValueError as exc:
            raise SdlcError(
                status_code=502,
                code="sdlc_bad_response",
                message="The SDLC Service answered with something that is not JSON",
                retryable=False,
            ) from exc
        if not isinstance(envelope, dict) or "data" not in envelope:
            raise SdlcError(
                status_code=502,
                code="sdlc_bad_response",
                message="The SDLC Service answered without the documented envelope",
                retryable=False,
            )
        return SdlcReply(status_code=response.status_code, data=envelope["data"])


def work_item_path(work_item_id: str, *rest: str) -> str:
    """`/v1/work-items/{id}` and what follows it, with the id made safe for a path."""
    return "/".join(["/v1/work-items", quote(work_item_id, safe=""), *rest])
