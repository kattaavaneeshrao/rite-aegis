"""Compact JWS (EdDSA) tokens in both directions, bound to the request body.

The format is the one Aegis already signs its action tokens with: header `alg: EdDSA`, claims
`iss aud iat exp jti`, plus `bh`, the base64url SHA-256 of the exact body bytes, so a captured
token cannot be reused with a different body. Single use of `jti` is the caller's job.

A token may also name the request it is for: `htm` (the method) and `htu` (the path, without the query). When it
does, both must match the request; a receiver can require them (`require_binding`). The gateway's own tokens always
carry them.

`verify_signed` checks everything but the body, so the receiver can refuse a bad token before it reads the body;
`check_body` then checks `bh` against the bytes. `verify_token` does both.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import uuid
from collections.abc import Mapping
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from sdlc_public_api.keys import Signer, b64url_encode

DEFAULT_LIFETIME_SECONDS = 60


class TokenError(Exception):
    """A token was refused. `code` is stable and safe to show to the caller.

    Codes: malformed, bad_alg, unknown_kid, bad_signature, wrong_issuer, wrong_audience, expired,
    not_yet_valid, lifetime_too_long, wrong_request, unbound, body_mismatch.
    """

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


def _b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _json_segment(value: Mapping[str, Any]) -> str:
    return b64url_encode(json.dumps(value, separators=(",", ":"), sort_keys=True).encode())


def sign(signer: Signer, claims: Mapping[str, Any]) -> str:
    """Return a compact JWS over `claims`, with `kid` taken from the signer."""
    header: dict[str, Any] = {"alg": "EdDSA", "typ": "JWT", "kid": signer.key_id}
    signing_input = f"{_json_segment(header)}.{_json_segment(claims)}"
    return f"{signing_input}.{b64url_encode(signer.sign_bytes(signing_input.encode('ascii')))}"


def body_hash(raw: bytes) -> str:
    """Return the base64url (no padding) SHA-256 of `raw`, the value of the `bh` claim."""
    return b64url_encode(hashlib.sha256(raw).digest())


def make_token(
    signer: Signer,
    *,
    iss: str,
    aud: str,
    body: bytes,
    lifetime: int = DEFAULT_LIFETIME_SECONDS,
    jti: str | None = None,
    now: float | None = None,
    method: str | None = None,
    path: str | None = None,
) -> tuple[str, str]:
    """Sign a single-use token for one request body (and, given them, one method and path).

    Args:
        signer: Key to sign with.
        iss: Issuer, our `service_id`.
        aud: Audience, the receiving service.
        body: The exact bytes that will be sent.
        lifetime: Seconds the token stays valid.
        now: Issue time in Unix seconds; defaults to the current time.
        jti: Token id; defaults to a fresh UUID. Events use their `event_id` so the receiver can dedupe.
        method: The request's method, as the `htm` claim.
        path: The request's path (no query), as the `htu` claim.

    Returns:
        The token and its `jti`.
    """
    issued = int(time.time() if now is None else now)
    token_id = jti or str(uuid.uuid4())
    claims: dict[str, Any] = {
        "iss": iss,
        "aud": aud,
        "iat": issued,
        "exp": issued + lifetime,
        "jti": token_id,
        "bh": body_hash(body),
    }
    if method is not None:
        claims["htm"] = method.upper()
    if path is not None:
        claims["htu"] = path
    return sign(signer, claims), token_id


def _parse(token: str) -> tuple[dict[str, Any], dict[str, Any], str, bytes]:
    try:
        header_segment, claims_segment, signature_segment = token.split(".")
        header = json.loads(_b64url_decode(header_segment))
        claims = json.loads(_b64url_decode(claims_segment))
        signature = _b64url_decode(signature_segment)
    except ValueError as exc:  # split, base64, JSON and UTF-8 errors are all ValueErrors
        raise TokenError("malformed", "not a compact JWS") from exc
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise TokenError("malformed", "header and claims must be JSON objects")
    return header, claims, f"{header_segment}.{claims_segment}", signature


def _public_key(jwks: Mapping[str, Any], kid: object) -> Ed25519PublicKey:
    keys = jwks.get("keys")
    if isinstance(keys, list):
        for key in keys:
            if isinstance(key, dict) and key.get("kid") == kid:
                x = key.get("x")
                if not isinstance(x, str):
                    break
                try:
                    return Ed25519PublicKey.from_public_bytes(_b64url_decode(x))
                except ValueError as exc:
                    raise TokenError("bad_signature", "the published key is not an Ed25519 key") from exc
    raise TokenError("unknown_kid", f"no key with id {kid!r}")


def _int_claim(claims: Mapping[str, Any], name: str) -> int:
    value = claims.get(name)
    # bool is an int subclass; `true` is not a timestamp
    if isinstance(value, bool) or not isinstance(value, int):
        raise TokenError("malformed", f"claim {name} must be an integer")
    return value


def _audience_matches(aud: Any, expected: str) -> bool:
    if isinstance(aud, str):
        return aud == expected
    return isinstance(aud, list) and expected in aud


def verify_token(
    token: str,
    jwks: Mapping[str, Any],
    *,
    expected_iss: str,
    expected_aud: str,
    body: bytes,
    max_lifetime: int,
    skew: int,
    now: float | None = None,
    method: str | None = None,
    path: str | None = None,
    require_binding: bool = False,
) -> dict[str, Any]:
    """Check a token and return its claims: `verify_signed`, then `check_body`.

    Raises:
        TokenError: With the code of the first check that failed.
    """
    claims = verify_signed(
        token,
        jwks,
        expected_iss=expected_iss,
        expected_aud=expected_aud,
        max_lifetime=max_lifetime,
        skew=skew,
        now=now,
        method=method,
        path=path,
        require_binding=require_binding,
    )
    check_body(claims, body)
    return claims


def verify_signed(
    token: str,
    jwks: Mapping[str, Any],
    *,
    expected_iss: str,
    expected_aud: str,
    max_lifetime: int,
    skew: int,
    now: float | None = None,
    method: str | None = None,
    path: str | None = None,
    require_binding: bool = False,
) -> dict[str, Any]:
    """Check everything about a token but its body hash, and return its claims.

    The signature is checked before any claim is trusted. Checks run in this order: shape,
    algorithm, key id, signature, issuer, audience, `iat`, `exp`, lifetime, `jti`, method and path.

    Args:
        token: The compact JWS from the request.
        jwks: The sender's published key set.
        expected_iss: The issuer we accept.
        expected_aud: The audience we require, our own `service_id`.
        max_lifetime: Longest `exp - iat` we accept, in seconds.
        skew: Clock difference we tolerate, in seconds.
        now: Current time in Unix seconds; defaults to the system clock.
        method: The request's method; checked against `htm` when the token has it.
        path: The request's path (no query); checked against `htu` when the token has it.
        require_binding: Refuse a token without `htm` and `htu` (`unbound`). The method and path are checked only
            when both are given.

    Returns:
        The verified claims.

    Raises:
        TokenError: With the code of the first check that failed.
    """
    header, claims, signing_input, signature = _parse(token)
    if header.get("alg") != "EdDSA":
        raise TokenError("bad_alg", "only EdDSA is accepted")
    public_key = _public_key(jwks, header.get("kid"))
    try:
        public_key.verify(signature, signing_input.encode("ascii"))
    except InvalidSignature as exc:
        raise TokenError("bad_signature", "signature does not match") from exc

    if claims.get("iss") != expected_iss:
        raise TokenError("wrong_issuer", "unexpected issuer")
    if not _audience_matches(claims.get("aud"), expected_aud):
        raise TokenError("wrong_audience", "token is for another audience")
    current = time.time() if now is None else now
    iat = _int_claim(claims, "iat")
    exp = _int_claim(claims, "exp")
    if iat > current + skew:
        raise TokenError("not_yet_valid", "token was issued in the future")
    if exp < current - skew:
        raise TokenError("expired", "token has expired")
    if exp - iat > max_lifetime:
        raise TokenError("lifetime_too_long", "token lives longer than allowed")
    if not isinstance(claims.get("jti"), str) or not claims["jti"]:
        raise TokenError("malformed", "claim jti must be a non-empty string")
    _check_request(claims, method, path, require_binding)
    return claims


def _check_request(claims: Mapping[str, Any], method: str | None, path: str | None, required: bool) -> None:
    if method is None or path is None:
        return  # the receiver did not say which request it serves (a test, a reader of a stored token)
    htm, htu = claims.get("htm"), claims.get("htu")
    if htm is None and htu is None:
        if required:
            raise TokenError("unbound", "token must name the request's method and path (htm, htu)")
        return
    if (htm is not None and htm != (method or "").upper()) or (htu is not None and htu != path):
        raise TokenError("wrong_request", "token was signed for another method or path")


def check_body(claims: Mapping[str, Any], body: bytes) -> None:
    """Check the token's `bh` against the exact body bytes.

    Raises:
        TokenError: `body_mismatch`.
    """
    claimed_hash = claims.get("bh")
    if not isinstance(claimed_hash, str) or not hmac.compare_digest(claimed_hash, body_hash(body)):
        raise TokenError("body_mismatch", "token was signed for a different body")


def peek_kid(token: str) -> object:
    """The header's `kid`, unchecked: only to know whether a cached key set has the key.

    Raises:
        TokenError: `malformed`.
    """
    header, _, _, _ = _parse(token)
    return header.get("kid")


def peek_issuer(token: str) -> str:
    """Return the `iss` claim without checking anything.

    Only for choosing which client's key set to verify against. Never trust the result before
    `verify_token` has accepted the token.

    Raises:
        TokenError: `malformed` if the token has no string `iss`.
    """
    _, claims, _, _ = _parse(token)
    issuer = claims.get("iss")
    if not isinstance(issuer, str) or not issuer:
        raise TokenError("malformed", "claim iss must be a non-empty string")
    return issuer
