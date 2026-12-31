"""RiteSync's action endpoint for tests (tests/product_endpoint.py), run in-process.

Executor tests call it through httpx's ASGI transport, so they exercise the real contract
behaviour (signature checks, single-use tokens, idempotency, scripted failures) without a
container.
"""

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.executor.endpoints import static_endpoints
from app.executor.signing import LocalKeySigner, generate_private_key_pem
from tests import product_endpoint

MOCK = product_endpoint
MOCK_URL = "http://ritesync-mock.test"
# As LOCAL_STACK's System Map would set it (story M-06).
ENDPOINTS = static_endpoints({"RITESYNC/LOCAL_STACK": MOCK_URL}, timeout_seconds=2)


def make_signer(key_id: str = "aegis-test-1") -> LocalKeySigner:
    key = serialization.load_pem_private_key(generate_private_key_pem(), password=None)
    assert isinstance(key, Ed25519PrivateKey)
    return LocalKeySigner(key, key_id)


def fresh_mock(signer: LocalKeySigner) -> httpx.ASGITransport:
    """Reset the endpoint, trust `signer`'s key, and return a transport to it."""
    MOCK.reset()
    MOCK.use_jwks({"keys": [signer.public_jwk()]})
    return httpx.ASGITransport(app=MOCK.app)


def executions() -> dict[str, dict[str, object]]:
    """What the endpoint has been asked to run."""
    return dict(MOCK._executions)
