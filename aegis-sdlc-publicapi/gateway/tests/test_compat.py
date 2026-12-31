import base64
import json

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from sdlc_public_api.jws import body_hash, make_token, sign, verify_token
from sdlc_public_api.keys import LocalKeySigner, b64url_encode, public_jwks

ISS = "public-api"
AUD = "aegis"
BODY = b'{"event":"incident.opened"}'
NOW = 1_700_000_000.0
KID = "public-api-1"


def _signer() -> LocalKeySigner:
    return LocalKeySigner(Ed25519PrivateKey.generate(), KID)


def _decode_segment(segment: str) -> bytes:
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def test_make_token_output_verifies_with_verify_token_and_back() -> None:
    signer = _signer()
    jwks = public_jwks(signer)

    token, _ = make_token(signer, iss=ISS, aud=AUD, body=BODY, now=NOW)
    verify_token(token, jwks, expected_iss=ISS, expected_aud=AUD, body=BODY, max_lifetime=60, skew=30, now=NOW)

    # A token built by hand with the same claims must also verify with the same verifier.
    claims = {
        "iss": ISS,
        "aud": AUD,
        "iat": int(NOW),
        "exp": int(NOW) + 60,
        "jti": "manual-1",
        "bh": body_hash(BODY),
    }
    manual = sign(signer, claims)
    verify_token(manual, jwks, expected_iss=ISS, expected_aud=AUD, body=BODY, max_lifetime=60, skew=30, now=NOW)


def test_header_is_exactly_alg_typ_kid() -> None:
    signer = _signer()

    token, _ = make_token(signer, iss=ISS, aud=AUD, body=BODY, now=NOW)
    header_segment = token.split(".")[0]

    assert json.loads(_decode_segment(header_segment)) == {"alg": "EdDSA", "typ": "JWT", "kid": KID}
    # Byte-for-byte: compact JSON with sorted keys, as Aegis writes it.
    assert header_segment == b64url_encode(b'{"alg":"EdDSA","kid":"public-api-1","typ":"JWT"}')
