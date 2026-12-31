"""Finding a connector class from its type name, which is what makes instances plug-and-play.

A connector package advertises itself with a Python entry point, so installing the package is enough:

```toml
[project.entry-points."aegis.connectors"]
loki-tail = "aegis_connector_loki:LokiTailConnector"
```

``spec.type: loki-tail`` in an instance file then finds it. Tests can use ``register`` instead.
"""

from __future__ import annotations

from importlib.metadata import entry_points

from aegis_connector.base import Connector
from aegis_connector.errors import ConfigError

ENTRY_POINT_GROUP = "aegis.connectors"

_registered: dict[str, type[Connector]] = {}


def register(connector_type: str, connector_class: type[Connector]) -> None:
    """Make ``connector_class`` available under ``connector_type`` (replaces an earlier registration)."""
    _registered[connector_type] = connector_class


def unregister(connector_type: str) -> None:
    _registered.pop(connector_type, None)


def available() -> list[str]:
    """Every connector type that can be loaded, sorted. Does not import the connector packages."""
    discovered = {entry.name for entry in entry_points(group=ENTRY_POINT_GROUP)}
    return sorted(discovered | set(_registered))


def load(connector_type: str) -> type[Connector]:
    """The connector class for a type. Raises ``ConfigError`` naming the types that are installed."""
    if connector_type in _registered:
        return _registered[connector_type]
    for entry in entry_points(group=ENTRY_POINT_GROUP, name=connector_type):
        loaded = entry.load()
        if not (isinstance(loaded, type) and issubclass(loaded, Connector)):
            raise ConfigError(f"the entry point for '{connector_type}' is not a Connector subclass")
        return loaded
    installed = ", ".join(available()) or "none installed"
    raise ConfigError(
        f"no connector of type '{connector_type}' is installed",
        hint=f"install its package. Available types: {installed}",
    )
