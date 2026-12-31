"""Compact JWS (EdDSA) tokens in both directions, bound to the request body.

The format is the one Aegis already signs its action tokens with: header `alg: EdDSA`, claims
`iss aud iat exp jti`, plus `bh`, the base64url SHA-256 of the exact body bytes, so a captured
token cannot be reused with a different body. Single use of `jti` is the caller's job
(`request_nonces`).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import uuid
from collections.abc import Mapping
from typing import TYPE_CHECKING

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.security.keys import b64url_encode

if TYPE_CHECKING:
    from aegis_sdlc.security.keys import Signer

DEFAULT_LIFETIME_SECONDS = 60


class TokenError(Exception):
    """A token was refused. `code` is stable and safe to show to the caller.

    Codes: malformed, bad_alg, unknown_kid, bad_signature, wrong_issuer, wrong_audience, expired,
    not_yet_valid, lifetime_too_long, body_mismatch.
    """

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


def _b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _json_segment(value: Mapping[str, JsonValue]) -> str:
    return b64url_encode(json.dumps(value, separators=(",", ":"), sort_keys=True).encode())


def sign(signer: Signer, claims: Mapping[str, JsonValue]) -> str:
    """Return a compact JWS over `claims`, with `kid` taken from the signer."""
    header: dict[str, JsonValue] = {"alg": "EdDSA", "typ": "JWT", "kid": signer.key_id}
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
) -> tuple[str, str]:
    """Sign a single-use token for one request body.

    Args:
        signer: Key to sign with.
        iss: Issuer, our `service_id`.
        aud: Audience, the receiving service.
        body: The exact bytes that will be sent.
        lifetime: Seconds the token stays valid.
        now: Issue time in Unix seconds; defaults to the current time.
        jti: Token id; defaults to a fresh UUID. Events use their `event_id` so the receiver can dedupe.

    Returns:
        The token and its `jti`.
    """
    issued = int(time.time() if now is None else now)
    token_id = jti or str(uuid.uuid4())
    claims: dict[str, JsonValue] = {
        "iss": iss,
        "aud": aud,
        "iat": issued,
        "exp": issued + lifetime,
        "jti": token_id,
        "bh": body_hash(body),
    }
    return sign(signer, claims), token_id


def _parse(token: str) -> tuple[dict[str, JsonValue], dict[str, JsonValue], str, bytes]:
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


def _public_key(jwks: Mapping[str, JsonValue], kid: object) -> Ed25519PublicKey:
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


def _int_claim(claims: Mapping[str, JsonValue], name: str) -> int:
    value = claims.get(name)
    # bool is an int subclass; `true` is not a timestamp
    if isinstance(value, bool) or not isinstance(value, int):
        raise TokenError("malformed", f"claim {name} must be an integer")
    return value


def _audience_matches(aud: JsonValue, expected: str) -> bool:
    if isinstance(aud, str):
        return aud == expected
    return isinstance(aud, list) and expected in aud


def verify_token(
    token: str,
    jwks: Mapping[str, JsonValue],
    *,
    expected_iss: str,
    expected_aud: str,
    body: bytes,
    max_lifetime: int,
    skew: int,
    now: float | None = None,
) -> dict[str, JsonValue]:
    """Check a token and return its claims.

    The signature is checked before any claim is trusted. Checks run in this order: shape,
    algorithm, key id, signature, issuer, audience, `iat`, `exp`, lifetime, body hash.

    Args:
        token: The compact JWS from the request.
        jwks: The sender's published key set.
        expected_iss: The issuer we accept.
        expected_aud: The audience we require, our own `service_id`.
        body: The exact request body bytes.
        max_lifetime: Longest `exp - iat` we accept, in seconds.
        skew: Clock difference we tolerate, in seconds.
        now: Current time in Unix seconds; defaults to the system clock.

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
    claimed_hash = claims.get("bh")
    if not isinstance(claimed_hash, str) or not hmac.compare_digest(claimed_hash, body_hash(body)):
        raise TokenError("body_mismatch", "token was signed for a different body")
    return claims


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
