from __future__ import annotations

from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from aegis_sdlc.security.keys import (
    LocalKeySigner,
    SigningUnavailableError,
    generate_private_key_pem,
    public_jwks,
)


def test_signer_loads_generated_key_and_publishes_its_kid(signing_key_file: Path) -> None:
    signer = LocalKeySigner.from_file(signing_key_file, "sdlc-9", "local")
    jwk = signer.public_jwk()
    assert public_jwks(signer) == {"keys": [jwk]}
    assert jwk["kid"] == "sdlc-9"
    assert (jwk["kty"], jwk["crv"], jwk["alg"], jwk["use"]) == ("OKP", "Ed25519", "EdDSA", "sig")


def test_production_refuses_a_key_file(signing_key_file: Path) -> None:
    with pytest.raises(SigningUnavailableError, match="production"):
        LocalKeySigner.from_file(signing_key_file, "sdlc-1", "production")


def test_missing_key_file_names_the_fix(tmp_path: Path) -> None:
    with pytest.raises(SigningUnavailableError, match="generate-signing-key"):
        LocalKeySigner.from_file(tmp_path / "absent.pem", "sdlc-1", "local")


def test_garbage_in_key_file_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "bad.pem"
    path.write_text("not a key")
    with pytest.raises(SigningUnavailableError, match="not an unencrypted PEM"):
        LocalKeySigner.from_file(path, "sdlc-1", "local")


def test_non_ed25519_key_is_refused(tmp_path: Path) -> None:
    rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path = tmp_path / "rsa.pem"
    path.write_bytes(
        rsa_key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    with pytest.raises(SigningUnavailableError, match="not an Ed25519"):
        LocalKeySigner.from_file(path, "sdlc-1", "local")


def test_generated_pem_is_an_ed25519_private_key() -> None:
    key = serialization.load_pem_private_key(generate_private_key_pem(), password=None)
    assert isinstance(key, Ed25519PrivateKey)
