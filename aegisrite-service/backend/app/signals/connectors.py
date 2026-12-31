"""One Loki connector instance per environment whose saved System Map has a Loki (G15, M-04).

The instance is what an instance file would hold (connectors/loki-tail/README.md), made from the
map instead. Secrets stay references, `map://token`, `map://username`, `map://password`; each
runner gets a resolver over its own source's secrets, opened from the map in memory and never
written anywhere.
"""

from collections.abc import Mapping

from aegis_connector.errors import ConfigError
from aegis_connector.instance import ConnectorInstance, parse_instance
from aegis_connector.secrets import SchemeSecretResolver, split_reference

from app.settings import LokiSource

CONNECTOR_TYPE = "loki-tail"
SCHEME = "map"


def instance_id(source: LokiSource) -> str:
    """Also names the instance's cursor file, so it must stay stable for an environment."""
    return f"{source.product.lower()}-{source.environment.lower()}-loki"


class MapSecretResolver:
    """`map://<field>`: one of the source's secrets, as its saved map holds it."""

    def __init__(self, secrets: Mapping[str, str]) -> None:
        self._secrets = dict(secrets)

    def resolve(self, reference: str) -> str:
        _, name = split_reference(reference)
        value = self._secrets.get(name)
        if not value:
            raise ConfigError(
                f"the System Map has no {name} for this Loki",
                hint="set it on the Loki component, test the connection and save the map",
            )
        return value


def resolver_for(source: LokiSource) -> SchemeSecretResolver:
    return SchemeSecretResolver({SCHEME: MapSecretResolver(source.secrets)})


def client_settings(source: LokiSource) -> tuple[dict[str, object], dict[str, str]]:
    """The connector's config and secrets in clear, for tools that read Loki directly."""
    config: dict[str, object] = {
        "url": source.url,
        "selector": source.selector,
        "auth": source.auth,
    }
    if source.tenant:
        config["tenant"] = source.tenant
    return config, {k: v for k, v in source.secrets.items() if v}


def build_instance(source: LokiSource) -> ConnectorInstance:
    config, _ = client_settings(source)
    secrets: dict[str, str] = {}
    if source.auth == "bearer":
        secrets["token"] = f"{SCHEME}://token"
    if source.auth == "basic":
        secrets["username"] = f"{SCHEME}://username"
        secrets["password"] = f"{SCHEME}://password"
    document = {
        "apiVersion": "aegis/v1",
        "kind": "ConnectorInstance",
        "metadata": {
            "id": instance_id(source),
            "product": source.product,
            "environment": source.environment,
        },
        "spec": {
            "type": CONNECTOR_TYPE,
            "schedule": {"interval": source.poll_seconds},
            "config": config,
            "secrets": secrets,
        },
    }
    return parse_instance(document, source=f"{source.product}/{source.environment} (System Map)")
