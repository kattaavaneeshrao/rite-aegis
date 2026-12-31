"""Freshness or SLA breaches: a table that misses its expected load (detection plan 6.2).

Each application's freshness schedule, set by an Admin in the Catalog or by a pack import and kept
in the database (app.services.log_settings, story A-04), lists the tables it loads on a schedule:
how often, how much grace, and the event that marks a finished load (RiteSync logs
`load.finished` with the table in `entity_id`). A table whose last finished load is older than
its interval plus its grace has breached. It is checked only once its first load has been seen,
so a restart never makes every table look late. The fallback opens U01 for a breach at once.

Each last load is also saved to `table_freshness` for the console's Data Freshness view (console
plan C4); `unsaved()` names those not written yet.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import yaml
from aegis_connector.events import SignalEvent
from pydantic import BaseModel, ConfigDict, Field

from app.schemas.signals import Candidate, EvidenceLine
from app.services.packs import PACKS_DIR
from app.signals.anomaly.conditions import Conditions
from app.signals.prefilter import evidence_line


class FreshnessTable(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    entity: str = Field(min_length=1)
    every_minutes: int = Field(gt=0)
    grace_minutes: int = Field(ge=0)
    event: str = "load.finished"


class FreshnessConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tables: list[FreshnessTable] = Field(default_factory=list)


def load_freshness(product: str, packs_dir: Path = PACKS_DIR) -> FreshnessConfig:
    """A pack's schedule from its source file, for tests and tools; Aegis reads the database."""
    path = packs_dir / product.lower() / "freshness.yaml"
    if not path.is_file():
        return FreshnessConfig()
    return FreshnessConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")) or {})


@dataclass(slots=True)
class _LastLoad:
    at: datetime
    line: EvidenceLine
    component: str
    saved: bool = False


LoadKey = tuple[str, str, str]  # product, environment, table


class Freshness:
    def __init__(self, configs: dict[str, FreshnessConfig], conditions: Conditions) -> None:
        self._tables = {
            (product, table.entity): table
            for product, config in configs.items()
            for table in config.tables
        }
        self._conditions = conditions
        self._last: dict[tuple[str, str, str], _LastLoad] = {}  # product, environment, table

    @property
    def table_count(self) -> int:
        return len(self._tables)

    def unsaved(self) -> list[tuple[LoadKey, datetime]]:
        """Last loads not yet written to `table_freshness`."""
        return [(key, last.at) for key, last in self._last.items() if not last.saved]

    def mark_saved(self, key: LoadKey, at: datetime) -> None:
        """`at` was written; a newer load seen meanwhile stays unsaved."""
        last = self._last.get(key)
        if last is not None and last.at == at:
            last.saved = True

    def observe(self, event: SignalEvent) -> list[Candidate]:
        if not self._tables or event.entity_id is None:
            return []
        table = self._tables.get((event.product, event.entity_id))
        if table is None:
            return []
        attributes = event.data.get("attributes")
        happened = attributes.get("event") if isinstance(attributes, dict) else None
        if happened != table.event:
            return []
        key = (event.product, event.environment, table.entity)
        previous = self._last.get(key)
        if previous is None or event.time >= previous.at:
            self._last[key] = _LastLoad(
                event.time, evidence_line(event), event.component_instance_id or "unknown"
            )
        self._conditions.release(
            "freshness_breach", event.product, event.environment, table.entity, table.entity
        )
        return []

    def tick(self, now: datetime) -> list[Candidate]:
        out: list[Candidate] = []
        for (product, environment, entity), last in self._last.items():
            table = self._tables[(product, entity)]
            due = last.at + timedelta(minutes=table.every_minutes + table.grace_minutes)
            if now < due:
                continue
            candidate = self._conditions.hold(
                "freshness_breach",
                product=product,
                environment=environment,
                component=entity,
                key=entity,
                at=now,
                evidence=[last.line],
                entity=entity,
                details={
                    "expected_every_minutes": table.every_minutes,
                    "grace_minutes": table.grace_minutes,
                    "last_load_at": last.at.isoformat(),
                    "late_minutes": int((now - due).total_seconds() // 60),
                },
            )
            if candidate:
                out.append(candidate)
        return out
