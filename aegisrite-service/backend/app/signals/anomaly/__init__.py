"""The rule-free checks (story 07, detection plan 6.2): problems no rule describes.

    checks = AnomalyChecks.create(config, freshness_configs)
    checks.load(templates, baselines)            # what was learned before
    candidates = checks.observe(signal)          # for every normalised signal
    candidates = checks.tick(now)                # every few seconds: silence, freshness

Four checks raise candidates without any rule: a new error type, an error-rate spike, a
freshness or SLA breach, and silence. A condition still holding after ANOMALY_PERSIST_MINUTES is
raised again for the fallback. No AI is involved.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

from aegis_connector.events import SignalEvent

from app.schemas.signals import Candidate
from app.services.app_settings import AppOverrides
from app.signals.anomaly.conditions import AnomalySettings, Conditions
from app.signals.anomaly.freshness import Freshness, FreshnessConfig
from app.signals.anomaly.rates import Baseline, BaselineKey, Rates
from app.signals.anomaly.templates import NewErrorTypes, TemplateKey, TemplateRecord

__all__ = [
    "AnomalyChecks",
    "AnomalySettings",
    "Baseline",
    "BaselineKey",
    "TemplateKey",
    "TemplateRecord",
]


@dataclass
class AnomalyChecks:
    config: AnomalySettings
    conditions: Conditions
    templates: NewErrorTypes
    rates: Rates
    freshness: Freshness

    @classmethod
    def create(
        cls,
        config: AnomalySettings,
        freshness: dict[str, FreshnessConfig],
    ) -> "AnomalyChecks":
        conditions = Conditions(config)
        return cls(
            config,
            conditions,
            NewErrorTypes(config, conditions),
            Rates(config, conditions),
            Freshness(freshness, conditions),
        )

    def load(
        self,
        templates: Iterable[tuple[TemplateKey, TemplateRecord]],
        baselines: Iterable[tuple[BaselineKey, Baseline]],
    ) -> None:
        """What history taught: known templates (never new again) and baselines (spike and
        silence work once one has ANOMALY_MIN_BASELINE_DAYS days)."""
        for template_key, record in templates:
            self.templates.load(template_key, record)
        for baseline_key, baseline in baselines:
            self.rates.baselines[baseline_key] = baseline

    def set_overrides(self, overrides: AppOverrides) -> None:
        """An Admin's per-application settings (silence, quiet start, lines before a new error)."""
        self.rates.set_overrides(overrides)
        self.templates.set_overrides(overrides)

    def observe(self, event: SignalEvent) -> list[Candidate]:
        return [
            *self.templates.observe(event),
            *self.rates.observe(event),
            *self.freshness.observe(event),
        ]

    def tick(self, now: datetime) -> list[Candidate]:
        candidates = [*self.rates.tick(now), *self.freshness.tick(now)]
        # A new error type not seen for a grouping window has stopped.
        self.conditions.release_idle(
            now, ["new_error_type"], timedelta(minutes=self.config.group_minutes)
        )
        return candidates

    def warm_environments(self) -> set[tuple[str, str]]:
        """Environments with at least one warm baseline: spike and silence work there."""
        needed = self.config.min_baseline_days
        return {(k[0], k[1]) for k, b in self.rates.baselines.items() if b.samples >= needed}
