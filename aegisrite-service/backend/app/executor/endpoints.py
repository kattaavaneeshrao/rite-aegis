"""Where each environment's approved actions are sent: the Action endpoint on its saved System Map
(story M-06), read at every call, so a saved change applies at once. Nothing about it is read
from .env; Aegis's signing key, which the product verifies every call by, stays there.

The endpoint's own authentication comes on top of the signed single-use token every call
carries (`Authorization: Bearer <token>`): an API key in a header of the map's choosing (for a
gateway in front of the product), or a client certificate (mutual TLS).
"""

import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.integrations.maps import saved_components
from app.integrations.secrets import SecretBox, SecretsUnavailableError
from app.repositories.product_repo import ProductRepository

logger = logging.getLogger(__name__)
ACTIONS = "actions"
API_KEY = "Signed token + API key"
MUTUAL_TLS = "Mutual TLS"


@dataclass(frozen=True)
class ActionEndpoint:
    url: str
    timeout_seconds: float
    # Extra headers (an API key), and a client certificate with its key: never printed.
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)
    client_cert_pem: str | None = field(default=None, repr=False)


# (product, environment) -> its endpoint, or None when its map has none.
EndpointLookup = Callable[[str, str], Awaitable[ActionEndpoint | None]]


def endpoint_from_component(
    values: Mapping[str, Any], secrets: Mapping[str, str]
) -> ActionEndpoint:
    headers: dict[str, str] = {}
    cert: str | None = None
    if values.get("auth") == API_KEY and secrets.get("api_key"):
        headers[str(values.get("api_key_header") or "X-API-Key")] = secrets["api_key"]
    if values.get("auth") == MUTUAL_TLS:
        cert = secrets.get("client_cert")
    return ActionEndpoint(
        url=str(values["url"]).rstrip("/"),
        timeout_seconds=float(values.get("timeout_seconds") or 20),
        headers=headers,
        client_cert_pem=cert,
    )


class MapEndpoints:
    """Reads the environment's saved map at each call."""

    def __init__(
        self, session_factory: async_sessionmaker[AsyncSession], box: Callable[[], SecretBox]
    ) -> None:
        self._session_factory = session_factory
        self._box = box

    async def __call__(self, product: str, environment: str) -> ActionEndpoint | None:
        async with self._session_factory() as session:
            env = await ProductRepository(session).get_environment(product, environment)
            if env is None:
                return None
            try:
                found = await saved_components(session, env.id, self._box(), types={ACTIONS})
            except SecretsUnavailableError as exc:
                logger.error(
                    "%s/%s: its action endpoint's sign-in can't be opened: %s",
                    product,
                    environment,
                    exc,
                )
                return None
        if not found:
            return None
        component, secrets = found[0]
        return endpoint_from_component(component.get("values", {}), secrets)


def static_endpoints(urls: Mapping[str, str], *, timeout_seconds: float = 20) -> EndpointLookup:
    """Fixed endpoints by "PRODUCT/ENVIRONMENT", for tests and tools without a database."""

    async def lookup(product: str, environment: str) -> ActionEndpoint | None:
        url = urls.get(f"{product}/{environment}")
        return ActionEndpoint(url, timeout_seconds) if url else None

    return lookup
