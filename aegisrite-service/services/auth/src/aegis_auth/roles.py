"""Who gets which roles, and the access token the Aegis backend accepts.

A person can hold several roles (an Operator who is also a CodeOwner). They get every role whose list they are on;
anyone at the domain on no list gets the default role. The lists live in the environment, so a change needs no code.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import jwt

from aegis_auth.config import ROLES, Settings


def roles_for(email: str, settings: Settings) -> list[str]:
    e = email.strip().lower()
    lists = {
        "Admin": settings.admin_emails,
        "Operator": settings.operator_emails,
        "CodeOwner": settings.codeowner_emails,
    }
    held = [r for r in ROLES if e in lists[r]]
    return held or [settings.default_role]


def issue_access_token(email: str, name: str, roles: list[str], settings: Settings, now: datetime | None = None) -> str:
    """The same token the backend's `create_access_token` makes: `sub`, `roles`, `iat`, `exp`, `iss`.

    Extra claims (`name`) are ignored by the backend."""
    issued = now or datetime.now(UTC)
    claims: dict[str, Any] = {
        "sub": email,
        "roles": roles,
        "iat": int(issued.timestamp()),
        "exp": int((issued + timedelta(minutes=settings.access_token_expire_minutes)).timestamp()),
        "iss": settings.jwt_issuer,
        "name": name,
    }
    return jwt.encode(claims, settings.jwt_secret.get_secret_value(), algorithm=settings.jwt_algorithm)


def read_access_token(token: str, settings: Settings) -> dict[str, Any]:
    """Verify one of our tokens (signature, expiry, issuer). Raises `jwt.PyJWTError` when it is not valid."""
    payload: dict[str, Any] = jwt.decode(
        token,
        settings.jwt_secret.get_secret_value(),
        algorithms=[settings.jwt_algorithm],
        issuer=settings.jwt_issuer,
        options={"require": ["sub", "exp", "iss"]},
    )
    return payload
