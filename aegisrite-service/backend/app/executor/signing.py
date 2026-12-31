"""Signs the single-use tokens that authorise each call to a product (TRD 16.4, decision E5).

Tokens are JSON Web Tokens signed with Ed25519 (`alg: EdDSA`), live 60 seconds and carry a
fresh `jti`, so a product can refuse a replay (contracts/action-endpoint.v1.yaml). Products
verify them against the key set Aegis publishes at /.well-known/jwks.json.

`LocalKeySigner` reads a PEM key file and is for LOCAL_STACK only: it refuses to load when
APP_ENV is production. The vault-backed signer arrives once Platform has chosen the vault.
"""

import base64
import json
import logging
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from app.core.config import settings

logger = logging.getLogger(__name__)

ISSUER = "aegis"
TOKEN_LIFETIME_SECONDS = 60


class SigningUnavailableError(Exception):
    """No key to sign with; actions hold until one is configured."""


class Signer(Protocol):
    key_id: str

    def sign(self, claims: dict[str, Any]) -> str: ...

    def public_jwk(self) -> dict[str, str]: ...


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _json_segment(value: dict[str, Any]) -> str:
    return _b64url(json.dumps(value, separators=(",", ":"), sort_keys=True).encode())


class LocalKeySigner:
    """Signs with an Ed25519 private key from a PEM file. Not for production."""

    def __init__(self, private_key: Ed25519PrivateKey, key_id: str) -> None:
        self._key = private_key
        self.key_id = key_id

    @classmethod
    def from_file(cls, path: Path, key_id: str, *, app_env: str) -> "LocalKeySigner":
        if app_env.lower() == "production":
            raise SigningUnavailableError(
                "A local signing key file is refused in production; use the vault signer"
            )
        try:
            key = serialization.load_pem_private_key(path.read_bytes(), password=None)
        except FileNotFoundError as exc:
            raise SigningUnavailableError(
                f"No signing key at {path}; `make up` or `make keys` creates it"
            ) from exc
        except ValueError as exc:
            raise SigningUnavailableError(f"{path} is not a PEM private key: {exc}") from exc
        if not isinstance(key, Ed25519PrivateKey):
            raise SigningUnavailableError(f"{path} is not an Ed25519 key")
        return cls(key, key_id)

    def sign(self, claims: dict[str, Any]) -> str:
        header = {"alg": "EdDSA", "typ": "JWT", "kid": self.key_id}
        signing_input = f"{_json_segment(header)}.{_json_segment(claims)}"
        signature = self._key.sign(signing_input.encode("ascii"))
        return f"{signing_input}.{_b64url(signature)}"

    def public_jwk(self) -> dict[str, str]:
        raw = self._key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
        )
        return {
            "kty": "OKP",
            "crv": "Ed25519",
            "x": _b64url(raw),
            "kid": self.key_id,
            "alg": "EdDSA",
            "use": "sig",
        }


def generate_private_key_pem() -> bytes:
    """A new Ed25519 private key as unencrypted PKCS#8 PEM, for `make signing-key`."""
    return Ed25519PrivateKey.generate().private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )


def load_signer() -> Signer:
    """The configured signer. Raises SigningUnavailableError when there is none."""
    return LocalKeySigner.from_file(
        Path(settings.action_signing_key_file),
        settings.action_signing_key_id,
        app_env=settings.app_env,
    )


@dataclass(frozen=True)
class ActionToken:
    token: str
    jti: str


def action_token(
    signer: Signer,
    *,
    product: str,
    action_code: str,
    incident_id: str,
    environment: str,
    entity: str,
    approval_id: str | None,
    now: float | None = None,
) -> ActionToken:
    """A single-use token for one call (contract: iss, aud, act, inc, env, entity, jti, iat,
    exp, and approval_id when a person approved)."""
    issued = int(now if now is not None else time.time())
    jti = str(uuid.uuid4())
    claims: dict[str, Any] = {
        "iss": ISSUER,
        "aud": product,
        "act": action_code,
        "inc": incident_id,
        "env": environment,
        "entity": entity,
        "jti": jti,
        "iat": issued,
        "exp": issued + TOKEN_LIFETIME_SECONDS,
    }
    if approval_id is not None:
        claims["approval_id"] = approval_id
    return ActionToken(token=signer.sign(claims), jti=jti)


def verify(token: str, jwks: dict[str, Any]) -> dict[str, Any]:
    """Check a token's EdDSA signature against a key set and return its claims. Products do
    this; Aegis uses it in tests. Raises ValueError if the token doesn't verify."""
    try:
        header_segment, claims_segment, signature_segment = token.split(".")
        header = json.loads(_b64url_decode(header_segment))
        claims = json.loads(_b64url_decode(claims_segment))
    except ValueError as exc:
        raise ValueError("not a JWT") from exc
    if header.get("alg") != "EdDSA":
        raise ValueError("not an EdDSA token")
    keys = [key for key in jwks.get("keys", []) if key.get("kid") == header.get("kid")]
    if not keys:
        raise ValueError(f"unknown key id {header.get('kid')!r}")
    public_key = Ed25519PublicKey.from_public_bytes(_b64url_decode(keys[0]["x"]))
    try:
        public_key.verify(
            _b64url_decode(signature_segment), f"{header_segment}.{claims_segment}".encode()
        )
    except InvalidSignature as exc:
        raise ValueError("bad signature") from exc
    if not isinstance(claims, dict):
        raise ValueError("claims are not an object")
    return claims
