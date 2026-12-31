"""Checking the compact JWS the SDLC service signs its calls with (contracts/sdlc-service.v1.yaml).

The format is the one Aegis signs its own action tokens with (`app.executor.signing`): header
`alg: EdDSA` and `kid`, claims `iss aud iat exp jti`, plus `bh`, the base64url SHA-256 of the exact
request body. This module is pure: it takes the token, the sender's key set and the body, and
either returns the claims or raises `TokenError` with the code of the first check that failed.
Single use of `jti` is the caller's job (`app.sdlc.auth`).

Order of checks: shape, algorithm, key, signature, issuer, audience, `iat`, `exp`, lifetime, `jti`,
body hash. The signature is checked before any claim is trusted. The algorithm is never taken from
the token's say-so beyond one exact value: `none`, the HMAC family and anything else is refused
before a key is looked at, so a public key cannot be passed off as an HMAC secret.
"""

import base64
import binascii
import hashlib
import hmac
import json
import re
import time
from dataclasses import dataclass
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

ALGORITHM = "EdDSA"
# A compact JWS segment: base64url without padding. Anything else (padding, whitespace, junk the
# lenient decoder would skip) is refused, so one signature has one spelling. An empty one is let
# through to the checks that follow: an unsigned token (`alg: none`) is refused as `bad_alg`.
_SEGMENT = re.compile(r"^[A-Za-z0-9_-]*$")
_JTI = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
# A token is three short segments; this bounds what is parsed.
MAX_TOKEN_CHARS = 4096
_ED25519_KEY_BYTES = 32
_SEGMENTS = 3  # header, claims, signature


class TokenError(Exception):
    """A token was refused. `code` is stable and safe to show to the caller.

    Codes: malformed, bad_alg, unknown_kid, bad_signature, wrong_issuer, wrong_audience, expired,
    not_yet_valid, lifetime_too_long, body_mismatch.
    """

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


@dataclass(frozen=True)
class Claims:
    """The claims of a token that passed every check."""

    iss: str
    aud: str
    jti: str
    iat: int
    exp: int
    kid: str


def b64url_encode(data: bytes) -> str:
    """Base64url without padding."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def body_hash(raw: bytes) -> str:
    """The value of the `bh` claim for a body: base64url (no padding) SHA-256."""
    return b64url_encode(hashlib.sha256(raw).digest())


def _decode(segment: str) -> bytes:
    if not _SEGMENT.fullmatch(segment):
        raise TokenError("malformed", "a segment is not base64url")
    try:
        return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))
    except (binascii.Error, ValueError) as exc:
        raise TokenError("malformed", "a segment is not base64url") from exc


def _parse(token: str) -> tuple[dict[str, Any], dict[str, Any], str, bytes]:
    if len(token) > MAX_TOKEN_CHARS:
        raise TokenError("malformed", "token is too long")
    parts = token.split(".")
    if len(parts) != _SEGMENTS:
        raise TokenError("malformed", "not a compact JWS")
    header_segment, claims_segment, signature_segment = parts
    try:
        header = json.loads(_decode(header_segment))
        claims = json.loads(_decode(claims_segment))
    except ValueError as exc:  # JSON and UTF-8 errors are ValueErrors
        raise TokenError("malformed", "header and claims must be JSON") from exc
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise TokenError("malformed", "header and claims must be JSON objects")
    return header, claims, f"{header_segment}.{claims_segment}", _decode(signature_segment)


def _public_key(jwks: dict[str, Any], kid: str) -> Ed25519PublicKey:
    keys = jwks.get("keys")
    for key in keys if isinstance(keys, list) else []:
        if not isinstance(key, dict) or key.get("kid") != kid:
            continue
        # A key that says it is for something else is not ours to use.
        if (
            key.get("kty") != "OKP"
            or key.get("crv") != "Ed25519"
            or key.get("alg", ALGORITHM) != ALGORITHM
            or key.get("use", "sig") != "sig"
        ):
            continue
        x = key.get("x")
        if not isinstance(x, str):
            continue
        try:
            raw = base64.urlsafe_b64decode(x + "=" * (-len(x) % 4))
            if len(raw) != _ED25519_KEY_BYTES:
                continue
            return Ed25519PublicKey.from_public_bytes(raw)
        except (binascii.Error, ValueError):
            continue
    raise TokenError("unknown_kid", "no usable key with that id")


def _int_claim(claims: dict[str, Any], name: str) -> int:
    value = claims.get(name)
    # bool is an int subclass; `true` is not a timestamp
    if isinstance(value, bool) or not isinstance(value, int):
        raise TokenError("malformed", f"claim {name} must be an integer")
    return value


def _audience_matches(aud: object, expected: str) -> bool:
    """A string equal to ours, or a list of exactly ours: a token also meant for someone else is
    not accepted (it could be one issued for another receiver)."""
    if isinstance(aud, str):
        return hmac.compare_digest(aud.encode(), expected.encode())
    return isinstance(aud, list) and aud == [expected]


def verify_token(
    token: str,
    jwks: dict[str, Any],
    *,
    issuer: str,
    audience: str,
    body: bytes,
    max_lifetime: int,
    skew: int,
    now: float | None = None,
) -> Claims:
    """Check a token and return its claims.

    Args:
        token: The compact JWS from the `Authorization: Bearer` header.
        jwks: The sender's published key set.
        issuer: The `iss` we accept (the SDLC service's id).
        audience: The `aud` we require (Aegis's id).
        body: The exact request body bytes (empty for a request without one).
        max_lifetime: The longest `exp - iat` accepted, in seconds.
        skew: The clock difference tolerated, in seconds.
        now: The current time in Unix seconds; the system clock when omitted.

    Raises:
        TokenError: With the code of the first check that failed.
    """
    header, claims, signing_input, signature = _parse(token)
    kid = header.get("kid")
    if header.get("alg") != ALGORITHM:
        raise TokenError("bad_alg", "only EdDSA is accepted")
    if "crit" in header:
        # An extension we do not understand must be refused (RFC 7515, 4.1.11).
        raise TokenError("malformed", "critical header parameters are not supported")
    if not isinstance(kid, str) or not kid:
        raise TokenError("malformed", "header kid must be a non-empty string")
    try:
        _public_key(jwks, kid).verify(signature, signing_input.encode("ascii"))
    except InvalidSignature as exc:
        raise TokenError("bad_signature", "signature does not match") from exc

    if claims.get("iss") != issuer:
        raise TokenError("wrong_issuer", "unexpected issuer")
    if not _audience_matches(claims.get("aud"), audience):
        raise TokenError("wrong_audience", "token is for another audience")
    current = time.time() if now is None else now
    iat = _int_claim(claims, "iat")
    exp = _int_claim(claims, "exp")
    if iat > current + skew:
        raise TokenError("not_yet_valid", "token was issued in the future")
    if exp < current - skew:
        raise TokenError("expired", "token has expired")
    if exp <= iat:
        raise TokenError("malformed", "exp must be after iat")
    if exp - iat > max_lifetime:
        raise TokenError("lifetime_too_long", "token lives longer than allowed")
    jti = claims.get("jti")
    if not isinstance(jti, str) or not _JTI.fullmatch(jti):
        raise TokenError("malformed", "claim jti must be 1 to 128 plain characters")
    claimed = claims.get("bh")
    if not isinstance(claimed, str) or not hmac.compare_digest(
        claimed.encode(), body_hash(body).encode()
    ):
        raise TokenError("body_mismatch", "token was signed for a different body")
    return Claims(iss=issuer, aud=audience, jti=jti, iat=iat, exp=exp, kid=kid)
