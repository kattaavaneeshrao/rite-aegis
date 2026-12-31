from __future__ import annotations

import base64
import json
from collections.abc import Callable, Mapping

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.security.jws import TokenError, body_hash, make_token, peek_issuer, sign, verify_token
from aegis_sdlc.security.keys import LocalKeySigner, Signer, public_jwks

NOW = 1_800_000_000
BODY = b'{"incident_id":"INC-1"}'
ISS = "aegis"
AUD = "aegis-sdlc"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _verify(
    token: str,
    signer: Signer,
    *,
    body: bytes = BODY,
    now: float = NOW,
    iss: str = ISS,
    aud: str = AUD,
    max_lifetime: int = 60,
    skew: int = 30,
) -> dict[str, JsonValue]:
    return verify_token(
        token,
        public_jwks(signer),
        expected_iss=iss,
        expected_aud=aud,
        body=body,
        max_lifetime=max_lifetime,
        skew=skew,
        now=now,
    )


def _token(signer: Signer, **overrides: JsonValue) -> str:
    """A valid token with some claims replaced; an override of None removes the claim."""
    claims: dict[str, JsonValue] = {
        "iss": ISS,
        "aud": AUD,
        "iat": NOW,
        "exp": NOW + 60,
        "jti": "jti-1",
        "bh": body_hash(BODY),
    }
    claims.update(overrides)
    return sign(signer, {k: v for k, v in claims.items() if v is not None})


def _expect(code: str, make: Callable[[], str], signer: Signer, *, body: bytes = BODY) -> None:
    with pytest.raises(TokenError) as raised:
        _verify(make(), signer, body=body)
    assert raised.value.code == code


def test_token_from_local_signer_verifies(signer: LocalKeySigner) -> None:
    token, jti = make_token(signer, iss=ISS, aud=AUD, body=BODY, now=NOW)
    claims = _verify(token, signer)
    assert claims["jti"] == jti
    assert claims["bh"] == body_hash(BODY)
    assert claims["exp"] == NOW + 60


def test_header_names_algorithm_and_key(signer: LocalKeySigner) -> None:
    token, _ = make_token(signer, iss=ISS, aud=AUD, body=BODY)
    header = json.loads(base64.urlsafe_b64decode(token.split(".")[0] + "=="))
    assert header == {"alg": "EdDSA", "kid": "sdlc-test", "typ": "JWT"}


def test_each_token_has_a_fresh_jti(signer: LocalKeySigner) -> None:
    first = make_token(signer, iss=ISS, aud=AUD, body=BODY)
    second = make_token(signer, iss=ISS, aud=AUD, body=BODY)
    assert first[1] != second[1]


def test_body_hash_is_unpadded_base64url_sha256() -> None:
    assert body_hash(b"") == "47DEQpj8HBSa-_TImW-5JCeuQeRkm5NMpJWZG3hSuFU"


def test_token_in_aegis_format_verifies() -> None:
    """Aegis signs with its own code (backend/app/executor/signing.py); rebuild its exact byte layout."""
    key = Ed25519PrivateKey.generate()

    def segment(value: Mapping[str, object]) -> str:
        return _b64(json.dumps(value, separators=(",", ":"), sort_keys=True).encode())

    header = {"alg": "EdDSA", "typ": "JWT", "kid": "aegis-1"}
    claims = {
        "iss": ISS,
        "aud": AUD,
        "act": "code_fix",
        "inc": "INC-1",
        "entity": "svc",
        "jti": "9f4e0c1e-0000-4000-8000-000000000000",
        "iat": NOW,
        "exp": NOW + 60,
        "bh": body_hash(BODY),
    }
    signing_input = f"{segment(header)}.{segment(claims)}"
    token = f"{signing_input}.{_b64(key.sign(signing_input.encode()))}"
    raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    jwks: dict[str, JsonValue] = {
        "keys": [
            {"kty": "OKP", "crv": "Ed25519", "x": _b64(raw), "kid": "aegis-1", "alg": "EdDSA", "use": "sig"}
        ]
    }
    verified = verify_token(
        token, jwks, expected_iss=ISS, expected_aud=AUD, body=BODY, max_lifetime=60, skew=30, now=NOW
    )
    assert verified["act"] == "code_fix"


def test_audience_may_be_a_list(signer: LocalKeySigner) -> None:
    assert _verify(_token(signer, aud=["other", AUD]), signer)["jti"] == "jti-1"


def test_malformed_token(signer: LocalKeySigner) -> None:
    _expect("malformed", lambda: "not-a-jwt", signer)


def test_malformed_when_segments_are_not_json_objects(signer: LocalKeySigner) -> None:
    token = f"{_b64(b'[]')}.{_b64(b'{}')}.{_b64(b'sig')}"
    _expect("malformed", lambda: token, signer)


def test_malformed_when_time_claim_is_not_an_integer(signer: LocalKeySigner) -> None:
    _expect("malformed", lambda: _token(signer, exp="soon"), signer)


def test_malformed_when_jti_is_missing(signer: LocalKeySigner) -> None:
    _expect("malformed", lambda: _token(signer, jti=None), signer)


def test_bad_alg(signer: LocalKeySigner) -> None:
    header = _b64(json.dumps({"alg": "HS256", "typ": "JWT", "kid": "sdlc-test"}).encode())
    token = f"{header}.{_b64(b'{}')}.{_b64(b'sig')}"
    _expect("bad_alg", lambda: token, signer)


def test_alg_none_is_refused(signer: LocalKeySigner) -> None:
    header = _b64(json.dumps({"alg": "none", "kid": "sdlc-test"}).encode())
    _expect("bad_alg", lambda: f"{header}.{_b64(b'{}')}.", signer)


def test_unknown_kid(signer: LocalKeySigner) -> None:
    other = LocalKeySigner(Ed25519PrivateKey.generate(), "someone-else")
    _expect("unknown_kid", lambda: _token(other), signer)


def test_bad_signature_from_another_key_with_same_kid(signer: LocalKeySigner) -> None:
    impostor = LocalKeySigner(Ed25519PrivateKey.generate(), signer.key_id)
    _expect("bad_signature", lambda: _token(impostor), signer)


def test_bad_signature_when_claims_are_tampered(signer: LocalKeySigner) -> None:
    header, _, signature = _token(signer).split(".")
    forged_claims = {"iss": ISS, "aud": AUD, "iat": NOW, "exp": NOW + 60, "jti": "x", "bh": "y"}
    forged = _b64(json.dumps(forged_claims).encode())
    _expect("bad_signature", lambda: f"{header}.{forged}.{signature}", signer)


def test_wrong_issuer(signer: LocalKeySigner) -> None:
    _expect("wrong_issuer", lambda: _token(signer, iss="mallory"), signer)


def test_wrong_audience(signer: LocalKeySigner) -> None:
    _expect("wrong_audience", lambda: _token(signer, aud="another-service"), signer)


def test_expired(signer: LocalKeySigner) -> None:
    _expect("expired", lambda: _token(signer, iat=NOW - 200, exp=NOW - 140), signer)


def test_expiry_within_skew_is_accepted(signer: LocalKeySigner) -> None:
    assert _verify(_token(signer, iat=NOW - 80, exp=NOW - 20), signer)["jti"] == "jti-1"


def test_not_yet_valid(signer: LocalKeySigner) -> None:
    _expect("not_yet_valid", lambda: _token(signer, iat=NOW + 120, exp=NOW + 180), signer)


def test_lifetime_too_long(signer: LocalKeySigner) -> None:
    _expect("lifetime_too_long", lambda: _token(signer, exp=NOW + 3600), signer)


def test_body_mismatch(signer: LocalKeySigner) -> None:
    _expect("body_mismatch", lambda: _token(signer), signer, body=b'{"incident_id":"INC-2"}')


def test_body_mismatch_when_bh_is_missing(signer: LocalKeySigner) -> None:
    _expect("body_mismatch", lambda: _token(signer, bh=None), signer)


def test_published_key_that_is_not_ed25519_is_refused(signer: LocalKeySigner) -> None:
    jwks: dict[str, JsonValue] = {"keys": [{"kid": signer.key_id, "x": _b64(b"short")}]}
    with pytest.raises(TokenError) as raised:
        verify_token(
            _token(signer),
            jwks,
            expected_iss=ISS,
            expected_aud=AUD,
            body=BODY,
            max_lifetime=60,
            skew=30,
            now=NOW,
        )
    assert raised.value.code == "bad_signature"


def test_jwks_without_keys_gives_unknown_kid(signer: LocalKeySigner) -> None:
    with pytest.raises(TokenError) as raised:
        verify_token(
            _token(signer),
            {},
            expected_iss=ISS,
            expected_aud=AUD,
            body=BODY,
            max_lifetime=60,
            skew=30,
            now=NOW,
        )
    assert raised.value.code == "unknown_kid"


def test_peek_issuer_reads_without_verifying(signer: LocalKeySigner) -> None:
    impostor = LocalKeySigner(Ed25519PrivateKey.generate(), "x")
    assert peek_issuer(_token(impostor, iss="aegis")) == "aegis"


@pytest.mark.parametrize("claims", [{}, {"iss": 5}, {"iss": ""}])
def test_peek_issuer_needs_a_string_issuer(signer: LocalKeySigner, claims: dict[str, JsonValue]) -> None:
    with pytest.raises(TokenError) as raised:
        peek_issuer(sign(signer, claims))
    assert raised.value.code == "malformed"


def test_peek_issuer_refuses_garbage() -> None:
    with pytest.raises(TokenError) as raised:
        peek_issuer("nope")
    assert raised.value.code == "malformed"


def test_make_token_can_use_a_given_jti(signer: LocalKeySigner) -> None:
    token, jti = make_token(signer, iss=ISS, aud=AUD, body=BODY, now=NOW, jti="01HEVENT")
    assert jti == "01HEVENT"
    assert _verify(token, signer)["jti"] == "01HEVENT"
