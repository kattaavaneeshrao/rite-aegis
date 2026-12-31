"""Signing keys: the `Signer` protocol and a PEM-file signer for local use.

`LocalKeySigner` follows the one in Aegis so both sides publish keys the same way. Callers that
run in production should load keys from the secret store instead of a file.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any, Protocol

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


class SigningUnavailableError(Exception):
    """There is no key to sign with; the service must not start (or must hold work) until there is."""


class Signer(Protocol):
    """Anything that can produce Ed25519 signatures and publish the matching public key."""

    key_id: str

    def sign_bytes(self, data: bytes) -> bytes:
        """Return the raw Ed25519 signature of `data`."""
        ...

    def public_jwk(self) -> dict[str, Any]:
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
    def from_file(cls, path: Path, key_id: str) -> LocalKeySigner:
        """Load a PKCS#8 PEM Ed25519 key.

        Args:
            path: Location of the PEM file.
            key_id: The `kid` published in the JWKS and put in every token header.

        Raises:
            SigningUnavailableError: If the file is missing or is not an unencrypted Ed25519 PEM key.
        """
        try:
            key = serialization.load_pem_private_key(path.read_bytes(), password=None)
        except FileNotFoundError as exc:
            raise SigningUnavailableError(f"No signing key at {path}") from exc
        except (ValueError, TypeError) as exc:
            raise SigningUnavailableError(f"{path} is not an unencrypted PEM private key: {exc}") from exc
        if not isinstance(key, Ed25519PrivateKey):
            raise SigningUnavailableError(f"{path} is not an Ed25519 key")
        return cls(key, key_id)

    def sign_bytes(self, data: bytes) -> bytes:
        """Return the raw Ed25519 signature of `data`."""
        return self._key.sign(data)

    def public_jwk(self) -> dict[str, Any]:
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


def public_jwks(signer: Signer, extra: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Return the key set to publish at `/.well-known/jwks.json`: the signing key, and `extra` public keys (a rotation's
    next or previous key) whose key ids differ from it."""
    current = signer.public_jwk()
    others = [k for k in extra or [] if k.get("kid") != current["kid"]]
    return {"keys": [current, *others]}


def read_extra_jwks(path: Path | None) -> list[dict[str, Any]]:
    """The public keys of a JWKS file (`extra_jwks_file`); none when unset.

    Raises:
        SigningUnavailableError: The file is unreadable, not a JWKS, or holds a private key or a key that is not an
            Ed25519 public key with a key id.
    """
    if path is None:
        return []
    try:
        document: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SigningUnavailableError(f"{path} is not a readable JWKS: {exc}") from exc
    keys = document.get("keys") if isinstance(document, dict) else None
    if not isinstance(keys, list):
        raise SigningUnavailableError(f"{path} is not a JWKS (no `keys` list)")
    found: list[dict[str, Any]] = []
    for key in keys:
        if (
            not isinstance(key, dict)
            or key.get("kty") != "OKP"
            or key.get("crv") != "Ed25519"
            or not isinstance(key.get("x"), str)
            or not isinstance(key.get("kid"), str)
            or "d" in key
        ):
            raise SigningUnavailableError(f"{path}: every key must be a public Ed25519 key with a kid")
        found.append({"kty": "OKP", "crv": "Ed25519", "x": key["x"], "kid": key["kid"], "alg": "EdDSA", "use": "sig"})
    return found
