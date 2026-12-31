"""The access token must be accepted by the Aegis backend as it is. The backend (backend/app/core/security.py on
aegis-foundation) signs and checks `{sub, roles, iat, exp, iss}` with HS256, issuer "aegis-auth". These tests check our
tokens against that contract with a plain HS256 decode, as the backend does (PyJWT since python-jose was dropped: it has an
unfixed algorithm-confusion flaw, CVE-2024-33663)."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta

import jwt
import pytest

from aegis_auth.config import Settings
from aegis_auth.roles import issue_access_token, read_access_token, roles_for

SECRET = "test-secret-at-least-16-characters"


def backend_decode(token: str, secret: str = SECRET) -> dict:
    """Exactly what the backend's decode_access_token does."""
    return jwt.decode(token, secret, algorithms=["HS256"])


def test_the_backend_accepts_our_token_and_reads_the_claims_it_needs(settings: Settings) -> None:
    token = issue_access_token("asha.rao@rite.digital", "Asha Rao", ["Operator", "CodeOwner"], settings)
    claims = backend_decode(token)
    assert claims["sub"] == "asha.rao@rite.digital" and claims["roles"] == ["Operator", "CodeOwner"]
    assert claims["iss"] == "aegis-auth" and claims["exp"] > time.time() and claims["iat"] <= time.time()


def test_the_token_expires_when_configured(settings: Settings) -> None:
    token = issue_access_token("a@rite.digital", "A", ["Admin"], settings)
    claims = backend_decode(token)
    assert abs((claims["exp"] - claims["iat"]) - settings.access_token_expire_minutes * 60) <= 1


def test_the_backend_refuses_an_expired_token(settings: Settings) -> None:
    token = issue_access_token("a@rite.digital", "A", ["Admin"], settings, now=datetime.now(UTC) - timedelta(hours=3))
    with pytest.raises(jwt.PyJWTError):
        backend_decode(token)


def test_the_backend_refuses_a_token_signed_with_another_secret(settings: Settings) -> None:
    token = issue_access_token("a@rite.digital", "A", ["Admin"], settings)
    with pytest.raises(jwt.PyJWTError):
        backend_decode(token, secret="a-different-secret-entirely-xxxx")


def test_we_refuse_a_token_the_backend_made_for_someone_else_with_another_issuer(settings: Settings) -> None:
    foreign = jwt.encode(
        {"sub": "x@rite.digital", "roles": ["Admin"], "exp": int(time.time()) + 600, "iss": "other"},
        SECRET,
        algorithm="HS256",
    )
    with pytest.raises(jwt.PyJWTError):
        read_access_token(foreign, settings)


def test_we_read_back_what_we_issued_and_refuse_tampering(settings: Settings) -> None:
    token = issue_access_token("a@rite.digital", "A", ["Admin"], settings)
    assert read_access_token(token, settings)["sub"] == "a@rite.digital"
    head, body, sig = token.split(".")
    with pytest.raises(jwt.PyJWTError):
        read_access_token(f"{head}.{body}x.{sig}", settings)


def test_role_lists_are_case_insensitive_and_order_is_stable(settings: Settings) -> None:
    assert roles_for("BOTH@rite.digital", settings) == ["Operator", "CodeOwner"]
    assert roles_for("admin@RITE.digital", settings) == ["Admin"]
