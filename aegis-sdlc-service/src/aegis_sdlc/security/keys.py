"""Signing keys: the `Signer` protocol, a PEM-file signer for local use and the public key set.

`LocalKeySigner` follows the one in Aegis (`backend/app/executor/signing.py`) so both sides
publish keys the same way. It refuses to load when `app_env` is production: keys come from the
secret store there.
"""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Protocol

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from aegis_sdlc.core.json_types import JsonValue


class SigningUnavailableError(Exception):
    """There is no key to sign with; the service must not start (or must hold work) until there is."""


class Signer(Protocol):
    """Anything that can produce Ed25519 signatures and publish the matching public key."""

    key_id: str

    def sign_bytes(self, data: bytes) -> bytes:
        """Return the raw Ed25519 signature of `data`."""
        ...

    def public_jwk(self) -> dict[str, JsonValue]:
        """Return the public key as a JWK (RFC 8037, OKP / Ed25519)."""
        ...


def b64url_encode(data: bytes) -> str:
    """Base64url without padding, as JWS requires."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


class LocalKeySigner:
    """Signs with an Ed25519 private key read from a PEM file. Not for production."""

    def __init__(self, private_key: Ed25519PrivateKey, key_id: str) -> None:
        self._key = private_key
        self.key_id = key_id

    @classmethod
    def from_file(cls, path: Path, key_id: str, app_env: str) -> LocalKeySigner:
        """Load a PKCS#8 PEM Ed25519 key.

        Args:
            path: Location of the PEM file.
            key_id: The `kid` published in the JWKS and put in every token header.
            app_env: The deployment environment; `production` is refused.

        Raises:
            SigningUnavailableError: In production, or if the file is missing or not an Ed25519 PEM key.
        """
        if app_env.lower() == "production":
            raise SigningUnavailableError(
                "A local signing key file is refused in production; keys come from the secret store"
            )
        try:
            key = serialization.load_pem_private_key(path.read_bytes(), password=None)
        except FileNotFoundError as exc:
            raise SigningUnavailableError(
                f"No signing key at {path}; `aegis-sdlc generate-signing-key --out {path}` creates one"
            ) from exc
        except (ValueError, TypeError) as exc:
            raise SigningUnavailableError(f"{path} is not an unencrypted PEM private key: {exc}") from exc
        if not isinstance(key, Ed25519PrivateKey):
            raise SigningUnavailableError(f"{path} is not an Ed25519 key")
        return cls(key, key_id)

    def sign_bytes(self, data: bytes) -> bytes:
        """Return the raw Ed25519 signature of `data`."""
        return self._key.sign(data)

    def public_jwk(self) -> dict[str, JsonValue]:
        """Return the public key as a JWK."""
        raw = self._key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
        )
        return {
            "kty": "OKP",
            "crv": "Ed25519",
            "x": b64url_encode(raw),
            "kid": self.key_id,
            "alg": "EdDSA",
            "use": "sig",
        }


def generate_private_key_pem() -> bytes:
    """Return a new Ed25519 private key as unencrypted PKCS#8 PEM."""
    return Ed25519PrivateKey.generate().private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )


def public_jwks(signer: Signer) -> dict[str, JsonValue]:
    """Return the key set to publish at `/.well-known/jwks.json`."""
    return {"keys": [signer.public_jwk()]}
