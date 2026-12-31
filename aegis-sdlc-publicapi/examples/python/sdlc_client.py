"""A small client for the SDLC service: signs every request, and checks the events the service sends back.

Needs only the standard library and `cryptography`. It follows `contracts/sdlc-service.v1.yaml`:

* every call carries `Authorization: Bearer <JWS>`, a compact token signed with Ed25519 (`alg: EdDSA`);
* the claims are `iss` (your client id), `aud` (the id of what you call: `public-api`, the Public API gateway, which is
  how clients reach the service; `aegis-sdlc` only when calling the service directly), `iat`, `exp` (at most 60 seconds
  after `iat`), `jti` (single use), `bh` (base64url SHA-256 of the exact body bytes you send), and `htm` and `htu`
  (the method and the path, without the query, of the request the token is for);
* events are signed the same way (through the gateway, `iss` is `public-api`); `verify_event` checks them against the
  sender's published keys.

This is a reference, not a supported library: read it, then copy what you need.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

TOKEN_LIFETIME_SECONDS = 60  # the service refuses a token that lives longer
CLOCK_SKEW_SECONDS = 30  # the service tolerates this much clock difference


def b64url(data: bytes) -> str:
    """Base64url without padding, as JWS requires."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _segment(value: dict[str, Any]) -> str:
    return b64url(json.dumps(value, separators=(",", ":"), sort_keys=True).encode())


def body_hash(body: bytes) -> str:
    """The `bh` claim: base64url SHA-256 of the exact bytes of the request body (of `b""` when there is none)."""
    return b64url(hashlib.sha256(body).digest())


def make_token(
    private_key: Ed25519PrivateKey,
    key_id: str,
    *,
    iss: str,
    aud: str,
    body: bytes,
    jti: str | None = None,
    method: str | None = None,
    path: str | None = None,
) -> str:
    """Sign a single-use token for one request body (and, given them, one method and path: `htm`, `htu`)."""
    now = int(time.time())
    header = {"alg": "EdDSA", "typ": "JWT", "kid": key_id}
    claims = {
        "iss": iss,
        "aud": aud,
        "iat": now,
        "exp": now + TOKEN_LIFETIME_SECONDS,
        "jti": jti or str(uuid.uuid4()),
        "bh": body_hash(body),
    }
    if method is not None:
        claims["htm"] = method.upper()
    if path is not None:
        claims["htu"] = path
    signing_input = f"{_segment(header)}.{_segment(claims)}"
    return f"{signing_input}.{b64url(private_key.sign(signing_input.encode('ascii')))}"


class TokenError(Exception):
    """A token from the service was refused; `str(error)` says which check failed."""


def verify_event(
    token: str, body: bytes, jwks: dict[str, Any], *, service_id: str, client_id: str, now: float | None = None
) -> dict[str, Any]:
    """Check the `Authorization: Bearer` token of an event the service POSTed to your webhook.

    Call it with the raw request body bytes, before you parse the JSON. Answer any 2xx to acknowledge an event, and
    dedupe on the event's `event_id` (it is also the token's `jti`): a retried delivery carries the same one.

    Args:
        token: The bearer token from the `Authorization` header.
        body: The exact request body bytes.
        jwks: The service's published keys (`GET /.well-known/jwks.json`).
        service_id: The sender's id: the `iss` you expect (`public-api` through the gateway; `aegis-sdlc` when the
            service calls you directly).
        client_id: Your own client id: the `aud` you expect.
        now: Unix time to check against (defaults to the system clock).

    Returns:
        The verified claims.

    Raises:
        TokenError: A check failed.
    """
    try:
        header_part, claims_part, signature_part = token.split(".")
        header = json.loads(b64url_decode(header_part))
        claims = json.loads(b64url_decode(claims_part))
        signature = b64url_decode(signature_part)
    except ValueError as exc:
        raise TokenError("malformed") from exc
    if header.get("alg") != "EdDSA":  # never trust the token to choose the algorithm
        raise TokenError("bad_alg")
    key = next((k for k in jwks.get("keys", []) if k.get("kid") == header.get("kid")), None)  # only keys you fetched
    if key is None:
        raise TokenError("unknown_kid")
    try:
        Ed25519PublicKey.from_public_bytes(b64url_decode(key["x"])).verify(
            signature, f"{header_part}.{claims_part}".encode("ascii")
        )
    except (InvalidSignature, ValueError, KeyError) as exc:
        raise TokenError("bad_signature") from exc
    if claims.get("iss") != service_id:
        raise TokenError("wrong_issuer")
    aud = claims.get("aud")
    if aud != client_id and not (isinstance(aud, list) and client_id in aud):
        raise TokenError("wrong_audience")
    current = time.time() if now is None else now
    if claims["iat"] > current + CLOCK_SKEW_SECONDS:
        raise TokenError("not_yet_valid")
    if claims["exp"] < current - CLOCK_SKEW_SECONDS:
        raise TokenError("expired")
    if not hmac.compare_digest(str(claims.get("bh")), body_hash(body)):
        raise TokenError("body_mismatch")
    return claims  # the caller still has to refuse a `jti` it has seen before


class SdlcError(Exception):
    """The service answered with an error: `status`, the stable `code` and the `message`."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(f"{status} {code}: {message}")
        self.status, self.code, self.message = status, code, message


class SdlcClient:
    """Calls the service's client endpoints. Every response body is the contract's envelope; `data` is returned."""

    def __init__(
        self, base_url: str, *, client_id: str, key_pem: Path, key_id: str, service_id: str = "public-api"
    ) -> None:
        key = serialization.load_pem_private_key(key_pem.read_bytes(), password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise ValueError("the key must be an Ed25519 private key (PKCS#8 PEM)")
        self._key, self._kid = key, key_id
        self._base = base_url.rstrip("/")
        self._client_id, self._service_id = client_id, service_id

    def _call(self, method: str, path: str, payload: Any = None, *, idempotency_key: str | None = None) -> Any:
        body = b"" if payload is None else json.dumps(payload, separators=(",", ":")).encode()
        headers = {
            "Authorization": "Bearer "
            + make_token(
                self._key,
                self._kid,
                iss=self._client_id,
                aud=self._service_id,
                body=body,
                method=method,
                path=urllib.parse.urlsplit(self._base + path).path,
            )
        }
        if payload is not None:
            headers["Content-Type"] = "application/json"
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        request = urllib.request.Request(self._base + path, data=body or None, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 (the caller supplies base_url)
                return json.loads(response.read())["data"]
        except urllib.error.HTTPError as exc:
            detail = json.loads(exc.read() or b"{}").get("error") or {}
            raise SdlcError(exc.code, detail.get("code", "error"), detail.get("message", exc.reason)) from exc

    def submit(self, work_item: dict[str, Any], idempotency_key: str) -> dict[str, Any]:
        """`POST /v1/work-items`. Sending the same key and body again returns the stored item, not a second one."""
        return self._call("POST", "/v1/work-items", work_item, idempotency_key=idempotency_key)

    def get(self, work_item_id: str) -> dict[str, Any]:
        return self._call("GET", f"/v1/work-items/{work_item_id}")

    def steps(self, work_item_id: str, after: int | None = None, limit: int = 50) -> Any:
        query = f"?limit={limit}" + (f"&after={after}" if after is not None else "")
        return self._call("GET", f"/v1/work-items/{work_item_id}/steps{query}")

    def events(self, after: str | None = None, limit: int = 50) -> Any:
        """`GET /v1/events`: your event stream, oldest first (use it to catch up if your webhook was down)."""
        query = f"?limit={limit}" + (f"&after={after}" if after else "")
        return self._call("GET", f"/v1/events{query}")

    def answer(self, work_item_id: str, question_id: str, answer: str, answered_by: str) -> dict[str, Any]:
        body = {"question_id": question_id, "answer": answer, "answered_by": answered_by}
        return self._call("POST", f"/v1/work-items/{work_item_id}/answers", body)

    def cancel(self, work_item_id: str, by: str, reason: str) -> dict[str, Any]:
        return self._call("POST", f"/v1/work-items/{work_item_id}/cancel", {"by": by, "reason": reason})

    def request_changes(self, work_item_id: str, by: str, comments: list[Any]) -> dict[str, Any]:
        return self._call("POST", f"/v1/work-items/{work_item_id}/changes-requested", {"by": by, "comments": comments})


def fetch_jwks(base_url: str) -> dict[str, Any]:
    """The service's public keys: `GET /.well-known/jwks.json` (no token needed). Cache them for a few minutes."""
    with urllib.request.urlopen(base_url.rstrip("/") + "/.well-known/jwks.json", timeout=30) as response:  # noqa: S310
        return json.loads(response.read())
