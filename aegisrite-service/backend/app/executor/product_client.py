"""Calls a product's action endpoint (contracts/action-endpoint.v1.yaml, TRD 15.5).

This is the only code in Aegis that calls `/aegis/actions/*`; a test checks that. Every call
carries a fresh single-use token. A retried start sends the same Idempotency-Key, so the
product never runs one attempt twice (TRD 6.9).

Errors the product could get past by trying again (connection failures, timeouts, 429 and
5xx) raise `ProductUnavailableError`, which the caller lets Core retry. Everything else is a
`ProductRefusedError`: the call was refused and trying again won't change that.
"""

import ssl
from collections.abc import Mapping
from typing import Any

import httpx

from app.integrations.tls import client_context


class ProductUnavailableError(Exception):
    """The product could not be reached or answered with a temporary error."""


class ProductRefusedError(Exception):
    """The product refused the call (RFC 9457 problem details)."""

    def __init__(self, status: int, code: str, detail: str) -> None:
        super().__init__(f"{status} {code}: {detail}")
        self.status = status
        self.code = code
        self.detail = detail


class ProductClient:
    def __init__(
        self,
        base_url: str,
        *,
        timeout_seconds: float,
        transport: httpx.AsyncBaseTransport | None = None,
        headers: Mapping[str, str] | None = None,
        client_cert_pem: str | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self._transport = transport
        # The endpoint's own authentication, from its System Map (story M-06): an API key header
        # for a gateway in front of the product, or a client certificate for mutual TLS.
        self._headers = dict(headers or {})
        self._client_cert_pem = client_cert_pem

    async def check_precondition(
        self, action_code: str, parameters: dict[str, Any], token: str
    ) -> tuple[bool, str | None]:
        """Whether the action's precondition holds now (BR-APR-04)."""
        body = await self._request(
            "GET",
            f"/aegis/actions/{action_code}/precondition",
            token,
            params={name: str(value) for name, value in parameters.items()},
        )
        ok = body.get("ok")
        if not isinstance(ok, bool):
            raise ProductRefusedError(502, "invalid_response", "precondition answer has no `ok`")
        reason = body.get("reason")
        return ok, reason if isinstance(reason, str) else None

    async def start(
        self, action_code: str, parameters: dict[str, Any], idempotency_key: str, token: str
    ) -> str:
        """Start the action; returns the product's execution id."""
        body = await self._request(
            "POST",
            f"/aegis/actions/{action_code}",
            token,
            json={"parameters": parameters, "dry_run": False},
            headers={"Idempotency-Key": idempotency_key},
        )
        execution_id = body.get("execution_id")
        if not isinstance(execution_id, str) or not execution_id:
            raise ProductRefusedError(
                502, "invalid_response", "the product returned no execution id"
            )
        return execution_id

    async def execution_status(self, execution_id: str, token: str) -> tuple[str, Any]:
        """running, succeeded or failed, and the product's detail."""
        body = await self._request("GET", f"/aegis/actions/executions/{execution_id}", token)
        status = body.get("status")
        if status not in ("running", "succeeded", "failed"):
            raise ProductRefusedError(
                502, "invalid_response", f"unknown execution status {status!r}"
            )
        return str(status), body.get("detail")

    async def _request(
        self,
        method: str,
        path: str,
        token: str,
        *,
        params: dict[str, str] | None = None,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        # The signed token always wins: an endpoint's header can't replace it.
        request_headers = {**self._headers, "Authorization": f"Bearer {token}", **(headers or {})}
        verify: ssl.SSLContext | bool = (
            client_context(self._client_cert_pem) if self._client_cert_pem else True
        )
        try:
            async with httpx.AsyncClient(
                base_url=self.base_url,
                timeout=self.timeout_seconds,
                transport=self._transport,
                verify=verify,
            ) as client:
                response = await client.request(
                    method, path, params=params, json=json, headers=request_headers
                )
        except httpx.HTTPError as exc:
            raise ProductUnavailableError(f"{method} {path}: {exc!r}") from exc
        if response.status_code == 429 or response.status_code >= 500:
            raise ProductUnavailableError(f"{method} {path}: HTTP {response.status_code}")
        try:
            body = response.json()
        except ValueError as exc:
            raise ProductRefusedError(
                response.status_code, "invalid_response", "the answer was not JSON"
            ) from exc
        if not isinstance(body, dict):
            raise ProductRefusedError(response.status_code, "invalid_response", "not a JSON object")
        if response.status_code >= 400:
            raise ProductRefusedError(
                response.status_code,
                str(body.get("code") or "http_error"),
                str(body.get("detail") or body.get("title") or ""),
            )
        return body
