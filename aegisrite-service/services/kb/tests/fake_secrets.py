"""Made-up secrets for tests that check a secret is removed or never shown.

They are put together when a test runs, so no file holds a line that looks like a real credential and secret scanners
stay quiet. Nothing here opens anything.
"""

from __future__ import annotations

import secrets


def fake_api_key(prefix: str = "sk-") -> str:
    """``prefix`` and 16 random characters."""
    return prefix + secrets.token_hex(8)


def fake_private_key(body: str) -> str:
    """A PEM block with ``body`` where the key would be."""
    kind = "RSA PRIVATE KEY"
    return f"-----BEGIN {kind}-----\n{body}\n-----END {kind}-----"
