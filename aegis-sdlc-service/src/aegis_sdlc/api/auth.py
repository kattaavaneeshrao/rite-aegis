"""Request authentication: a signed, body-bound, single-use token from a known client."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_sdlc.api.deps import get_app_settings, get_jwks_cache
from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.database import get_session
from aegis_sdlc.core.errors import AppError
from aegis_sdlc.models.tables import Client
from aegis_sdlc.repositories import clients as clients_repo
from aegis_sdlc.repositories import nonces as nonces_repo
from aegis_sdlc.security.jwks_cache import JwksCache, JwksUnavailableError
from aegis_sdlc.security.jws import TokenError, peek_issuer, verify_token


def _unauthorized(code: str) -> AppError:
    # the code names the failed check, never anything about keys or claims
    return AppError(status_code=401, code=code, message="Authentication failed")


async def authenticated_client(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    settings: Annotated[Settings, Depends(get_app_settings)],
    cache: Annotated[JwksCache, Depends(get_jwks_cache)],
) -> Client:
    """FastAPI dependency: verify `Authorization: Bearer <JWS>` and return the calling client.

    The token must be signed by the client named in its own `iss`, be addressed to this service,
    be bound to the exact request body, and carry a `jti` not seen before. The `jti` is stored and
    committed at once, so a request that later fails still cannot be replayed.

    Raises:
        AppError: 401 with `unknown_client`, `replayed`, `jwks_unavailable` or a `TokenError` code.
    """
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise _unauthorized("malformed")
    body = await request.body()
    try:
        client = await clients_repo.get(session, peek_issuer(token))
        if client is None or not client.enabled:
            raise _unauthorized("unknown_client")
        claims = verify_token(
            token,
            await cache.get(client),
            expected_iss=client.id,
            expected_aud=settings.service_id,
            body=body,
            max_lifetime=settings.token_max_lifetime_seconds,
            skew=settings.clock_skew_seconds,
        )
    except TokenError as exc:
        raise _unauthorized(exc.code) from exc
    except JwksUnavailableError as exc:
        raise _unauthorized("jwks_unavailable") from exc

    jti, exp = claims["jti"], claims["exp"]
    if not isinstance(jti, str) or not isinstance(exp, int):  # verify_token already guarantees both
        raise _unauthorized("malformed")
    # kept past `exp` by the clock skew we accept, so a replay inside that window is still caught
    expires_at = datetime.fromtimestamp(exp, UTC) + timedelta(seconds=settings.clock_skew_seconds)
    if not await nonces_repo.claim(session, jti=jti, client_id=client.id, expires_at=expires_at):
        raise _unauthorized("replayed")
    await session.commit()
    return client
