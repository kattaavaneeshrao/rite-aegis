import json
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from sdlc_public_api.jws import TokenError, make_token, verify_token
from sdlc_public_api.keys import LocalKeySigner, b64url_encode, public_jwks

ISS = "public-api"
AUD = "aegis"
BODY = b'{"action":"approve"}'
NOW = 1_700_000_000.0
SKEW = 30


def _signer(kid: str = "public-api-1") -> LocalKeySigner:
    return LocalKeySigner(Ed25519PrivateKey.generate(), kid)


def _verify(
    token: str,
    jwks: dict[str, Any],
    *,
    aud: str = AUD,
    body: bytes = BODY,
    max_lifetime: int = 60,
    now: float = NOW,
) -> dict[str, Any]:
    return verify_token(
        token,
        jwks,
        expected_iss=ISS,
        expected_aud=aud,
        body=body,
        max_lifetime=max_lifetime,
        skew=SKEW,
        now=now,
    )


def _code(exc_info: pytest.ExceptionInfo[TokenError]) -> str:
    return exc_info.value.code


def test_token_from_make_token_verifies_with_signers_jwks() -> None:
    signer = _signer()
    token, jti = make_token(signer, iss=ISS, aud=AUD, body=BODY, now=NOW)

    claims = _verify(token, public_jwks(signer))

    assert claims["iss"] == ISS
    assert claims["aud"] == AUD
    assert claims["jti"] == jti


def test_tampered_body_is_refused_as_body_mismatch() -> None:
    signer = _signer()
    token, _ = make_token(signer, iss=ISS, aud=AUD, body=BODY, now=NOW)

    with pytest.raises(TokenError) as exc_info:
        _verify(token, public_jwks(signer), body=b'{"action":"reject"}')

    assert _code(exc_info) == "body_mismatch"


def test_wrong_audience_is_refused() -> None:
    signer = _signer()
    token, _ = make_token(signer, iss=ISS, aud="sdlc", body=BODY, now=NOW)

    with pytest.raises(TokenError) as exc_info:
        _verify(token, public_jwks(signer), aud=AUD)

    assert _code(exc_info) == "wrong_audience"


def test_alg_none_is_refused() -> None:
    signer = _signer()
    header = b64url_encode(b'{"alg":"none","typ":"JWT","kid":"public-api-1"}')
    claims_json = {"iss": ISS, "aud": AUD, "iat": int(NOW), "exp": int(NOW) + 60, "jti": "x", "bh": ""}
    claims = b64url_encode(json.dumps(claims_json).encode())
    token = f"{header}.{claims}."

    with pytest.raises(TokenError) as exc_info:
        _verify(token, public_jwks(signer))

    assert _code(exc_info) == "bad_alg"


def test_unknown_kid_is_refused() -> None:
    issuer = _signer(kid="public-api-2")
    token, _ = make_token(issuer, iss=ISS, aud=AUD, body=BODY, now=NOW)
    published = public_jwks(_signer(kid="public-api-1"))

    with pytest.raises(TokenError) as exc_info:
        _verify(token, published)

    assert _code(exc_info) == "unknown_kid"


def test_expired_token_is_refused() -> None:
    signer = _signer()
    token, _ = make_token(signer, iss=ISS, aud=AUD, body=BODY, lifetime=60, now=NOW)

    with pytest.raises(TokenError) as exc_info:
        _verify(token, public_jwks(signer), now=NOW + 60 + SKEW + 1)

    assert _code(exc_info) == "expired"


def test_lifetime_longer_than_allowed_is_refused() -> None:
    signer = _signer()
    token, _ = make_token(signer, iss=ISS, aud=AUD, body=BODY, lifetime=120, now=NOW)

    with pytest.raises(TokenError) as exc_info:
        _verify(token, public_jwks(signer), max_lifetime=60)

    assert _code(exc_info) == "lifetime_too_long"
