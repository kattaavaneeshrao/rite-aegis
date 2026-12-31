"""Where a product's logs come from (decisions G15, G17; story M-04).

Code asks `SourceSettings` for the products, their environments and each one's Loki; it never
reads those settings itself. They come from each environment's saved System Map
(`app.integrations.sources.load_sources`): an Admin adds the environment's Loki there, tests it
and saves, and the signals service picks it up without a restart.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal, Protocol

LokiAuth = Literal["none", "bearer", "basic"]


class SettingsError(ValueError):
    """Settings are missing or invalid. The message names every problem, so start-up can stop
    and say exactly what to fix."""


@dataclass(frozen=True, slots=True)
class LokiSource:
    """One product environment's Loki, as its saved System Map sets it."""

    product: str
    environment: str
    component_id: str
    url: str
    selector: str
    auth: LokiAuth
    tenant: str | None
    username: str | None
    grafana_url: str | None
    poll_seconds: float
    # The token or password, opened from the map. Never printed, never compared.
    secrets: Mapping[str, str] = field(default_factory=dict, repr=False, compare=False)
    # Changes whenever a setting or secret does: a running reader is restarted when it changes.
    fingerprint: str = ""


class SourceSettings(Protocol):
    def products(self) -> tuple[str, ...]:
        """Products whose logs Aegis reads, as registry keys."""

    def environments(self, product: str) -> tuple[str, ...]:
        """The environments of `product` that Aegis reads."""

    def loki(self, product: str, environment: str) -> LokiSource:
        """The Loki connection for one product environment."""

    def all_sources(self) -> tuple[LokiSource, ...]:
        """Every product environment Aegis reads."""
