"""Send a work item to the Public API the way Aegis does: signed with Aegis's key (a test helper).

    python tools/supervisor_lab/submit_work_item.py \
        --url http://localhost:8100 \
        --key path/to/aegis-action-signing.pem --kid <ACTION_SIGNING_KEY_ID> \
        --payload tools/supervisor_lab/work_item.example.json

The token is the one Aegis sends: Ed25519 JWS, `iss` = Aegis's client id (`aegis`), `aud` = the Public API's service id
(`public-api`), 60 s lifetime, a fresh `jti`, and `bh` = SHA-256 of the exact body bytes. Prints the status and body.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import time
import uuid
from pathlib import Path

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def token(key: Ed25519PrivateKey, kid: str, *, iss: str, aud: str, body: bytes) -> str:
    """A compact EdDSA JWS over the claims the Public API checks."""
    now = int(time.time())
    header = {"alg": "EdDSA", "typ": "JWT", "kid": kid}
    claims = {
        "iss": iss,
        "aud": aud,
        "iat": now,
        "exp": now + 60,
        "jti": uuid.uuid4().hex,
        "bh": _b64(hashlib.sha256(body).digest()),
    }
    signing_input = f"{_b64(json.dumps(header, separators=(',', ':')).encode())}.{_b64(json.dumps(claims, separators=(',', ':')).encode())}"
    return f"{signing_input}.{_b64(key.sign(signing_input.encode()))}"


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--url", required=True, help="Public API base URL, e.g. http://localhost:8100")
    parser.add_argument("--key", required=True, type=Path, help="Aegis's signing key (PEM, Ed25519)")
    parser.add_argument("--kid", required=True, help="its key id (Aegis's ACTION_SIGNING_KEY_ID)")
    parser.add_argument("--payload", required=True, type=Path, help="the work item JSON")
    parser.add_argument("--iss", default="aegis", help="Aegis's client id (PUBLIC_API_AEGIS_CLIENT_ID)")
    parser.add_argument("--aud", default="public-api", help="the Public API's id (PUBLIC_API_SERVICE_ID)")
    parser.add_argument("--idempotency-key", default=None, help="default: a new one each run")
    args = parser.parse_args()

    key = serialization.load_pem_private_key(args.key.read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise SystemExit("the key is not an Ed25519 private key")
    body = json.dumps(json.loads(args.payload.read_text(encoding="utf-8")), separators=(",", ":")).encode()
    headers = {
        "Authorization": f"Bearer {token(key, args.kid, iss=args.iss, aud=args.aud, body=body)}",
        "Content-Type": "application/json",
        "Idempotency-Key": args.idempotency_key or f"lab-{uuid.uuid4().hex[:12]}",
    }
    response = httpx.post(f"{args.url.rstrip('/')}/v1/work-items", content=body, headers=headers, timeout=30)
    print(response.status_code)
    try:
        print(json.dumps(response.json(), indent=2))
    except ValueError:
        print(response.text)


if __name__ == "__main__":
    main()
