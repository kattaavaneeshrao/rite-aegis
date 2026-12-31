"""Passwords (story A-02): scrypt hashes, and what a new password must be.

A hash is stored as `scrypt$<n>$<r>$<p>$<salt>$<key>` (base64), so its cost can be raised later
and older hashes still checked. Checking compares in constant time.
"""

import base64
import hashlib
import hmac
import secrets

from app.core.config import settings

N, R, P = 2**15, 8, 1
SALT_BYTES = 16
KEY_BYTES = 32
# scrypt needs about 128 * N * R bytes; allow it.
MAX_MEMORY = 64 * 1024 * 1024
MAX_LENGTH = 256


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _key(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=n, r=r, p=p, maxmem=MAX_MEMORY, dklen=KEY_BYTES
    )


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(SALT_BYTES)
    return f"scrypt${N}${R}${P}${_b64(salt)}${_b64(_key(password, salt, N, R, P))}"


def verify_password(password: str, stored: str | None) -> bool:
    """Whether `password` matches the stored hash; False for no hash or one it can't read."""
    if not stored or len(password) > MAX_LENGTH:
        return False
    try:
        scheme, n, r, p, salt, key = stored.split("$")
        if scheme != "scrypt":
            return False
        found = _key(password, base64.b64decode(salt), int(n), int(r), int(p))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(found, base64.b64decode(key))


def password_problem(password: str, *, email: str) -> str | None:
    """Why a new password can't be used, or None."""
    if len(password) < settings.password_min_length:
        return f"Use at least {settings.password_min_length} characters"
    if len(password) > MAX_LENGTH:
        return f"Use at most {MAX_LENGTH} characters"
    if password.strip().lower() == email.strip().lower():
        return "Don't use your email as your password"
    if len(set(password)) < 4:
        return "Use more different characters"
    return None
