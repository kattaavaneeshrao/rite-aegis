"""The signal sources, read from each environment's saved System Map (story M-04).

    sources = await load_sources(async_session_factory, secret_box())
    for source in sources.all_sources(): ...

Every registered product is a product the signals service handles (its topics, its mapping). An
environment is read when its saved map has a Loki: that component's settings and
secrets make its `LokiSource`. A Loki that can't be used (its secrets can't be opened) is not
read, and is listed in `failed` with the reason, so the console shows it as down rather than
quietly leaving it out. One whose product Aegis isn't set up to read yet (no log mapping) is
listed too, marked `needs_setup`: nothing is wrong with that Loki, so it shows as not monitored,
with what to set up. Its monitored components with an address are probed (story M-07).
"""

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.integrations.document import fingerprint
from app.integrations.maps import latest, opened_secrets, secret_states
from app.integrations.secrets import SecretBox, SecretsUnavailableError
from app.models.product import Environment, Product
from app.settings.sources import LokiAuth, LokiSource, SettingsError
from app.signals.probes import ProbeTarget, probe_targets

logger = logging.getLogger(__name__)
LOKI = "loki"
AUTH: dict[str, LokiAuth] = {"None": "none", "Bearer token": "bearer", "Basic": "basic"}


@dataclass(frozen=True)
class FailedSource:
    product: str
    environment: str
    reason: str
    # True when what's missing is on Aegis's side (the product has no log mapping), not a fault of
    # the Loki: it reads as not monitored rather than down.
    needs_setup: bool = False


@dataclass(frozen=True)
class MapSources:
    """A snapshot of every product and every environment's Loki; a `SourceSettings`."""

    product_keys: tuple[str, ...]
    sources: tuple[LokiSource, ...]
    failed: tuple[FailedSource, ...] = ()
    # The monitored components with an address to probe (story M-07).
    probes: tuple[ProbeTarget, ...] = ()

    def products(self) -> tuple[str, ...]:
        return self.product_keys

    def environments(self, product: str) -> tuple[str, ...]:
        return tuple(s.environment for s in self.sources if s.product == product)

    def loki(self, product: str, environment: str) -> LokiSource:
        found = next(
            (s for s in self.sources if (s.product, s.environment) == (product, environment)),
            None,
        )
        if found is None:
            failed = next(
                (f for f in self.failed if (f.product, f.environment) == (product, environment)),
                None,
            )
            raise SettingsError(
                f"{product}/{environment}: {failed.reason}"
                if failed
                else f"{product}/{environment} has no Loki on its saved System Map"
            )
        return found

    def all_sources(self) -> tuple[LokiSource, ...]:
        return self.sources

    def shape(self) -> tuple[str, ...]:
        """What the whole pipeline is built for: the products. A change here rebuilds it; any
        other change only starts or stops readers."""
        return self.product_keys


# The monitored types whose probe signs in with the box's credentials (story M-10).
SIGNED_PROBES = ("database", "bus")


async def _probe_secrets(
    session: AsyncSession, environment_id: Any, body: Mapping[str, Any], box: SecretBox
) -> dict[str, dict[str, str]]:
    found: dict[str, dict[str, str]] = {}
    for component in body.get("components", []):
        if component["type"] not in SIGNED_PROBES:
            continue
        try:
            found[component["id"]] = await opened_secrets(
                session, environment_id, component["id"], box, draft=False
            )
        except SecretsUnavailableError as exc:
            # Probed by its port only, and the reason is in the log.
            logger.error("%s: its stored sign-in can't be opened: %s", component["name"], exc)
    return found


def source_from_component(
    product: str,
    environment: str,
    component: Mapping[str, Any],
    secrets: Mapping[str, str],
    states: Mapping[str, str | None],
) -> LokiSource:
    """A saved Loki component as the signals service reads it. Its values were checked when the
    map was saved; the type's defaults are already filled in."""
    values = component.get("values", {})
    auth = AUTH[str(values.get("auth", "None"))]
    opened = {k: v for k, v in secrets.items() if k in ("token", "password")}
    if auth == "basic":
        opened["username"] = str(values.get("username", ""))
    return LokiSource(
        product=product,
        environment=environment,
        component_id=str(component["id"]),
        url=str(values["url"]).rstrip("/"),
        selector=str(values["selector"]),
        auth=auth,
        tenant=str(values["tenant"]) if values.get("tenant") else None,
        username=str(values["username"]) if auth == "basic" else None,
        grafana_url=str(values["grafana_url"]) if values.get("grafana_url") else None,
        poll_seconds=float(values["poll_seconds"]),
        secrets=opened,
        fingerprint=fingerprint(component, states),
    )


async def load_sources(
    session_factory: async_sessionmaker[AsyncSession], box: SecretBox
) -> MapSources:
    async with session_factory() as session:
        products = tuple(
            (await session.execute(select(Product.key).order_by(Product.key))).scalars()
        )
        rows = await session.execute(
            select(Environment, Product.key)
            .join(Product, Product.id == Environment.product_id)
            .order_by(Product.key, Environment.display_order)
        )
        sources: list[LokiSource] = []
        failed: list[FailedSource] = []
        probes: list[ProbeTarget] = []
        for env, product in rows.tuples():
            version = await latest(session, env.id)
            if version is None:
                continue
            probes += probe_targets(
                product,
                env.key,
                env.id,
                version.body,
                await _probe_secrets(session, env.id, version.body, box),
            )
            lokis = [c for c in version.body.get("components", []) if c["type"] == LOKI]
            for component in lokis[:1]:
                try:
                    secrets = await opened_secrets(
                        session, env.id, component["id"], box, draft=False
                    )
                except SecretsUnavailableError as exc:
                    failed.append(FailedSource(product, env.key, str(exc)))
                    continue
                states = (await secret_states(session, env.id, draft=False)).get(
                    component["id"], {}
                )
                sources.append(
                    source_from_component(
                        product, env.key, cast(dict[str, Any], component), secrets, states
                    )
                )
    return MapSources(products, tuple(sources), tuple(failed), tuple(probes))
