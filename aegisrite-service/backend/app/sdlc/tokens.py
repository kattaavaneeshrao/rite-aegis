"""Signs the tokens Aegis sends to the SDLC Service (contracts/sdlc-service.v1.yaml).

The same Ed25519 compact JWS as Aegis's action tokens (`app.executor.signing`, so the same key and
the same published key set), with the claims the contract names: `iss` (this client's id), `aud`
(the service's id), `iat`, `exp` (at most 60 seconds later), a single-use `jti`, and `bh`, the
base64url SHA-256 of the exact request body (of the empty string when there is none).
"""

import base64
import hashlib
import time
import uuid
from dataclasses import dataclass
from typing import Any

from app.executor.signing import TOKEN_LIFETIME_SECONDS, Signer


@dataclass(frozen=True)
class ServiceToken:
    token: str
    jti: str


def body_hash(body: bytes) -> str:
    """The `bh` claim: base64url (no padding) SHA-256 of the body bytes."""
    return base64.urlsafe_b64encode(hashlib.sha256(body).digest()).rstrip(b"=").decode("ascii")


def service_token(
    signer: Signer, *, issuer: str, audience: str, body: bytes, now: float | None = None
) -> ServiceToken:
    """A single-use token for one request to the SDLC Service, bound to its body."""
    issued = int(now if now is not None else time.time())
    jti = str(uuid.uuid4())
    claims: dict[str, Any] = {
        "iss": issuer,
        "aud": audience,
        "iat": issued,
        "exp": issued + TOKEN_LIFETIME_SECONDS,
        "jti": jti,
        "bh": body_hash(body),
    }
    return ServiceToken(token=signer.sign(claims), jti=jti)
