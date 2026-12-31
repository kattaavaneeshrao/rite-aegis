"""FastAPI dependencies for what `create_app` puts on `app.state`."""

from __future__ import annotations

from collections.abc import AsyncIterator

from fastapi import Request

from aegis_sdlc.core.config import Settings
from aegis_sdlc.integrations.code_hosts.provider import CodeHosts
from aegis_sdlc.security.jwks_cache import JwksCache
from aegis_sdlc.security.keys import Signer
from aegis_sdlc.tasks.dispatch import TaskDispatcher


def get_app_settings(request: Request) -> Settings:
    """The settings the app was created with."""
    settings: Settings = request.app.state.settings
    return settings


def get_signer(request: Request) -> Signer:
    """The signer for events and for the published key set."""
    signer: Signer = request.app.state.signer
    return signer


def get_jwks_cache(request: Request) -> JwksCache:
    """The shared cache of clients' key sets."""
    cache: JwksCache = request.app.state.jwks_cache
    return cache


def get_dispatcher(request: Request) -> TaskDispatcher:
    """Where routes enqueue background work (after commit)."""
    dispatcher: TaskDispatcher = request.app.state.dispatcher
    return dispatcher


async def get_code_hosts(request: Request) -> AsyncIterator[CodeHosts]:
    """The code host clients of one request: `app.state.code_hosts` when set (tests), else built from the settings."""
    shared: CodeHosts | None = getattr(request.app.state, "code_hosts", None)
    if shared is not None:
        yield shared
        return
    hosts = CodeHosts.from_settings(request.app.state.settings)
    try:
        yield hosts
    finally:
        await hosts.aclose()
