"""Made-up secrets for tests that check a secret is masked or never shown.

They are put together when a test runs, so no file holds a line that looks like a real
credential and secret scanners stay quiet. Nothing here opens anything.
"""

import base64
import json
import secrets


def _part(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def fake_jwt() -> str:
    """A token with the shape of a signed one: header, claims and a random signature."""
    header, claims = {"alg": "HS256"}, {"sub": "1234"}
    signature = secrets.token_bytes(32)
    return ".".join([*(_part(json.dumps(p).encode()) for p in (header, claims)), _part(signature)])


def fake_api_key() -> str:
    return "sk-" + secrets.token_hex(8)


def fake_password() -> str:
    return "pw-" + secrets.token_hex(8)
