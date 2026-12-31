"""Self-contained checks of the example client: `pip install cryptography pytest`, then `pytest examples/python`."""

from __future__ import annotations

import base64
import json
import time

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import sdlc_client as c


def _jwk(key: Ed25519PrivateKey, kid: str) -> dict:
    raw = key.public_key().public_bytes_raw()
    return {"keys": [{"kty": "OKP", "crv": "Ed25519", "kid": kid, "x": c.b64url(raw), "alg": "EdDSA", "use": "sig"}]}


def test_token_has_the_documented_claims_and_binds_the_body() -> None:
    key = Ed25519PrivateKey.generate()
    body = b'{"a":1}'
    token = c.make_token(key, "k1", iss="aegis", aud="aegis-sdlc", body=body)
    header, claims, _ = (json.loads(c.b64url_decode(p)) if i < 2 else p for i, p in enumerate(token.split(".")))
    assert header == {"alg": "EdDSA", "typ": "JWT", "kid": "k1"}
    assert set(claims) == {"iss", "aud", "iat", "exp", "jti", "bh"}
    assert claims["exp"] - claims["iat"] <= 60
    assert claims["bh"] == c.body_hash(body)
    assert c.body_hash(b"") == "47DEQpj8HBSa-_TImW-5JCeuQeRkm5NMpJWZG3hSuFU"  # SHA-256 of nothing, base64url


def test_each_token_is_single_use() -> None:
    key = Ed25519PrivateKey.generate()
    a = c.make_token(key, "k1", iss="aegis", aud="aegis-sdlc", body=b"")
    b = c.make_token(key, "k1", iss="aegis", aud="aegis-sdlc", body=b"")
    assert a != b


def _event(body: bytes, key: Ed25519PrivateKey, **claims) -> str:
    now = int(time.time())
    base = {"iss": "aegis-sdlc", "aud": "aegis", "iat": now, "exp": now + 60, "jti": "e1", "bh": c.body_hash(body)}
    base.update(claims)
    signing = f"{c._segment({'alg': 'EdDSA', 'typ': 'JWT', 'kid': 'svc'})}.{c._segment(base)}"
    return f"{signing}.{c.b64url(key.sign(signing.encode('ascii')))}"


def test_verify_event_accepts_a_good_event_and_refuses_bad_ones() -> None:
    key = Ed25519PrivateKey.generate()
    jwks, body = _jwk(key, "svc"), b'{"event_id":"e1"}'
    good = _event(body, key)
    assert c.verify_event(good, body, jwks, service_id="aegis-sdlc", client_id="aegis")["jti"] == "e1"
    for kwargs, why in [
        ({"body": body + b" "}, "body_mismatch"),
        ({"client_id": "someone-else"}, "wrong_audience"),
        ({"service_id": "not-the-service"}, "wrong_issuer"),
        ({"now": time.time() + 3600}, "expired"),
    ]:
        args = {"token": good, "body": body, "jwks": jwks, "service_id": "aegis-sdlc", "client_id": "aegis"}
        args.update(kwargs)
        with pytest.raises(c.TokenError, match=why):
            c.verify_event(**args)


def test_verify_event_refuses_other_algorithms_and_foreign_keys() -> None:
    key, other = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    body = b"{}"
    bad_alg = f"{c._segment({'alg': 'none', 'kid': 'svc'})}.{c._segment({'iss': 'aegis-sdlc'})}."
    with pytest.raises(c.TokenError, match="bad_alg"):
        c.verify_event(bad_alg, body, _jwk(key, "svc"), service_id="aegis-sdlc", client_id="aegis")
    with pytest.raises(c.TokenError, match="bad_signature"):  # signed by a key that is not the published one
        c.verify_event(_event(body, other), body, _jwk(key, "svc"), service_id="aegis-sdlc", client_id="aegis")
    with pytest.raises(c.TokenError, match="unknown_kid"):
        c.verify_event(_event(body, key), body, _jwk(key, "other-kid"), service_id="aegis-sdlc", client_id="aegis")


def test_a_token_can_name_its_request() -> None:
    key = Ed25519PrivateKey.generate()
    token = c.make_token(key, "k1", iss="aegis", aud="public-api", body=b"", method="post", path="/v1/work-items")
    claims = json.loads(base64.urlsafe_b64decode(token.split(".")[1] + "=="))
    assert (claims["htm"], claims["htu"], claims["aud"]) == ("POST", "/v1/work-items", "public-api")
