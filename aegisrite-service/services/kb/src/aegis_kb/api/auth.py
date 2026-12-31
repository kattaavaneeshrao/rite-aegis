"""Caller identity (TRD 16.1-16.3).

`aegis-api` is the confidential Entra client; it authenticates the user and mints a short-lived
service token for this service carrying the *verified* identity:

    sub, iss, aud, exp, product_ids[], groups[], max_sensitivity, scopes[]

This service trusts nothing else: product ids and ACL groups are never read from a request body
or query string. Scopes: `kb.read` (search), `kb.write` (sources, uploads, records, deletes),
`kb.admin` (quarantine release, dead-letter retry; implies the others).
"""

from __future__ import annotations

import uuid
from typing import Any

import jwt
from fastapi import Depends, Request

from aegis_kb.config import Settings
from aegis_kb.domain import CallerContext, Sensitivity
from aegis_kb.errors import PolicyDenied, Unauthenticated


def get_settings_dep(request: Request) -> Settings:
    settings: Settings = request.app.state.services.settings
    return settings


def _verification_key(settings: Settings) -> str:
    if settings.jwt_algorithm == "HS256":
        if settings.jwt_secret is None:
            raise Unauthenticated("token verification is not configured")
        return settings.jwt_secret.get_secret_value()
    if not settings.jwt_public_key:
        raise Unauthenticated("token verification is not configured")
    return settings.jwt_public_key


def verify_token(token: str, settings: Settings) -> CallerContext:
    try:
        claims: dict[str, Any] = jwt.decode(
            token,
            _verification_key(settings),
            algorithms=[
                settings.jwt_algorithm
            ],  # a fixed list: "none" and algorithm confusion are impossible
            audience=settings.jwt_audience,
            issuer=settings.jwt_issuer,
            options={"require": ["exp", "sub", "aud", "iss"]},
            leeway=10,
        )
    except jwt.PyJWTError as exc:
        raise Unauthenticated(f"invalid token: {type(exc).__name__}") from exc
    try:
        products = frozenset(uuid.UUID(str(p)) for p in claims.get("product_ids", []))
        groups = frozenset(str(g) for g in claims.get("groups", []))
        scopes_raw = claims.get("scopes", claims.get("scope", []))
        scopes = frozenset(scopes_raw.split() if isinstance(scopes_raw, str) else map(str, scopes_raw))
        sensitivity = int(claims.get("max_sensitivity", Sensitivity.CONFIDENTIAL))
    except (ValueError, TypeError, AttributeError) as exc:
        raise Unauthenticated("malformed identity claims") from exc
    if not 1 <= sensitivity <= 3:
        raise Unauthenticated("malformed identity claims")
    return CallerContext(
        subject=str(claims["sub"]),
        product_ids=products,
        groups=groups,
        max_sensitivity=sensitivity,
        scopes=scopes,
    )


def _dev_caller(request: Request) -> CallerContext:
    """Local development only (AEGIS_KB_AUTH_DISABLED, rejected outside env=local by Settings)."""
    products = frozenset(
        uuid.UUID(p.strip()) for p in request.headers.get("x-dev-product-ids", "").split(",") if p.strip()
    )
    groups = frozenset(
        g.strip() for g in request.headers.get("x-dev-groups", "aegis-ops").split(",") if g.strip()
    )
    return CallerContext(
        subject="dev",
        product_ids=products,
        groups=groups,
        max_sensitivity=Sensitivity.RESTRICTED,
        scopes=frozenset({"kb.admin"}),
    )


async def get_caller(request: Request, settings: Settings = Depends(get_settings_dep)) -> CallerContext:
    if settings.auth_disabled:
        try:
            return _dev_caller(request)
        except ValueError as exc:
            raise Unauthenticated("invalid X-Dev-Product-Ids") from exc
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise Unauthenticated("a bearer token is required")
    caller = verify_token(token.strip(), settings)
    request.state.caller = caller
    return caller


def require_scope(caller: CallerContext, scope: str) -> None:
    if not caller.has_scope(scope):
        raise PolicyDenied(f"missing scope {scope}")


def require_product(caller: CallerContext, product_id: uuid.UUID) -> None:
    if product_id not in caller.product_ids:
        raise PolicyDenied("no access to this product")


def reader(scope: str) -> Any:
    """Dependency: authenticated caller holding `scope`."""

    async def dep(caller: CallerContext = Depends(get_caller)) -> CallerContext:
        require_scope(caller, scope)
        return caller

    return dep
