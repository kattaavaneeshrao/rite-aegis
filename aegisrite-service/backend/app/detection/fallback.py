"""The deterministic fallback (story 08, detection plan 7.4): what happens to a candidate when
the Detect agent isn't there to decide (paused, not deployed, too slow or unavailable).

| Candidate | Fallback |
|---|---|
| Full rule match | Open the rule's incident at once, with the rule's tier and priority |
| Full rule match, its line naming no table | Open it at once, as Suspected (review S2-03) |
| Partial rule match | Nothing yet: a later full match opens it |
| Freshness or SLA breach | Open U01 at once, HIGH |
| A map component not answering its probe | Open U01 at once, HIGH (story M-07) |
| A new error type | Open U01 at once, LOW, as Suspected: reported on first sight |
| Spike or silence, not yet persisted | Nothing yet: the check raises it again if it persists |
| Spike or silence persisted ANOMALY_PERSIST_MINUTES | Open U01, priority from its impact |

Story 13 (detection plan 8.2):
- A U01 of low impact (a new error type, nothing visibly broken) opens as Suspected: nobody is
  sure it matters, so nothing is proposed until a person confirms it (G10). A person who decides
  it is noise mutes its error pattern from the incident, and it never opens again.
- A storm: once ANOMALY_STORM_COUNT unknown faults have opened on one product within
  ANOMALY_STORM_MINUTES, the next one still opens (or joins) its own U01, so every error is
  reported and can be confirmed, dismissed or muted on its own; it also opens (or joins) the
  product's single U02 "Many unknown faults" summary at HIGH, which lists them, and its own
  "opened" notification is left to the summary's, so people get one alert, not dozens.

No AI is involved, so known faults open within the 60 s target with the model off (AC5).
"""

import json
from dataclasses import dataclass
from datetime import UTC
from typing import Literal

from app.integrations.db_monitor import pool_text, slow_text
from app.integrations.types import TYPES
from app.schemas.incident import entity_name
from app.schemas.signals import Candidate
from app.services.platform_rules import STORM, UNCLASSIFIED

# Priority comes from impact, not from a rule (detection plan 8.2).
IMPACT_PRIORITY = {
    "freshness_breach": "HIGH",
    "unreachable": "HIGH",
    "db_pool": "HIGH",
    "db_slow": "MEDIUM",
    "rate_spike": "MEDIUM",
    "silence": "MEDIUM",
    "new_error_type": "LOW",
}


# What each rule-free check found, in words for a reason a person reads.
KIND_WORDS = {
    "new_error_type": "a new error type",
    "rate_spike": "an error-rate spike",
    "silence": "a source gone silent",
    "freshness_breach": "a missed load",
    "unreachable": "a component not answering",
    "db_slow": "a slow database",
    "db_pool": "a database short of connections",
}


# Kinds that open at once: the probe has already held its own threshold (several probes in a
# row) before it raised them.
OPENS_AT_ONCE = {
    "freshness_breach": "a freshness or SLA breach opens at once",
    "unreachable": "a component that stopped answering its probe opens at once",
    "db_slow": "a database answering far slower than usual, probe after probe, opens at once",
    "db_pool": "a database with nearly all its connections in use opens at once",
}


@dataclass(frozen=True, slots=True)
class Plan:
    action: Literal["open", "pending", "dismiss"]  # dismiss: only the agent (noise)
    reason: str
    rule_code: str | None = None
    entity: str | None = None
    priority: str | None = None  # None: the rule's own default
    classification: Literal["known_fault", "new_anomaly"] | None = None
    suspected: bool = False  # open as Suspected (story 11): nothing proposed until confirmed


def entity_from(candidate: Candidate) -> str | None:
    """What a rule fired on when its line named no entity of its own (the pre-filter's
    `details.entity_from`, review S2-03): e.g. the component. None when it named its own."""
    value = candidate.details.get("entity_from")
    return value if isinstance(value, str) else None


def fallback_plan(candidate: Candidate, *, persist_minutes: int) -> Plan:
    if candidate.kind == "rule_match":
        if candidate.match == "full":
            instead = entity_from(candidate)
            if instead is not None:
                # The rule's plan wants a table the line didn't name: a person looks first.
                return Plan(
                    "open",
                    f"an exact match of rule {candidate.rule_code}, but its line names no table "
                    f"(raised on its {instead}); it opens as Suspected so nothing is proposed "
                    "until a person confirms it",
                    rule_code=candidate.rule_code,
                    entity=candidate.entity,
                    classification="known_fault",
                    suspected=True,
                )
            return Plan(
                "open",
                f"an exact match of rule {candidate.rule_code}",
                rule_code=candidate.rule_code,
                entity=candidate.entity,
                classification="known_fault",
            )
        return Plan("pending", "a partial rule match; a full match or the agent decides it")
    entity = entity_name(candidate.entity, candidate.component)
    if candidate.kind in OPENS_AT_ONCE:
        return Plan(
            "open",
            OPENS_AT_ONCE[candidate.kind],
            rule_code=UNCLASSIFIED,
            entity=entity,
            priority=IMPACT_PRIORITY[candidate.kind],
            classification="new_anomaly",
        )
    if candidate.kind == "new_error_type":
        # Reported on first sight, like an error tracker; repeats join the same incident.
        return Plan(
            "open",
            "not a known fault: a new error type opens on first sight",
            rule_code=UNCLASSIFIED,
            entity=entity,
            priority=IMPACT_PRIORITY[candidate.kind],
            classification="new_anomaly",
            suspected=IMPACT_PRIORITY[candidate.kind] == "LOW",
        )
    if candidate.persisted_minutes >= persist_minutes:
        return Plan(
            "open",
            f"not a known fault: {KIND_WORDS.get(candidate.kind, candidate.kind)} persisting "
            f"{candidate.persisted_minutes} min",
            rule_code=UNCLASSIFIED,
            entity=entity,
            priority=IMPACT_PRIORITY[candidate.kind],
            classification="new_anomaly",
            suspected=IMPACT_PRIORITY[candidate.kind] == "LOW",
        )
    return Plan(
        "pending",
        f"not a known fault: {KIND_WORDS.get(candidate.kind, candidate.kind)} not yet persisting "
        f"{persist_minutes} min",
    )


def storm_summary(
    plan: Plan, product: str, recent_anomalies: int, *, storm_count: int
) -> Plan | None:
    """The product's U02 summary to open (or join) beside a U01, once `recent_anomalies` (the
    unclassified ones opened in the storm window) has reached `storm_count`; None otherwise.
    The U01 still opens: the summary never replaces an error's own incident. Every summary
    joins one incident: its grouping key is the product's."""
    if plan.action != "open" or plan.rule_code != UNCLASSIFIED or recent_anomalies < storm_count:
        return None
    return Plan(
        "open",
        f"many unknown faults: {recent_anomalies} on {product} already ({plan.reason})",
        rule_code=STORM,
        entity=product,
        priority=None,  # U02's own: HIGH
        classification="new_anomaly",
    )


def readable(line: str) -> str:
    """A log line as a person reads it: a JSON line (RiteSync's) becomes its message, with the
    level when it isn't INFO; anything else stays as it is."""
    text = line.strip()
    if not text.startswith("{"):
        return line
    try:
        found = json.loads(text)
    except ValueError:
        return line
    if not isinstance(found, dict):
        return line
    message = next((str(found[k]) for k in ("message", "msg", "log", "error") if found.get(k)), "")
    if not message:
        return line
    level = str(found.get("level") or "")
    return message if level.upper() in ("", "INFO", "DEBUG") else f"{level.upper()}: {message}"


def unreachable_text(candidate: Candidate) -> str:
    """A component that stopped answering, in words: its name (never `map-...`), what it is,
    where, since when, and what the probe got."""
    d = candidate.details
    type_ = TYPES.get(str(d.get("type")))
    kind = type_.name.lower() if type_ else str(d.get("type") or "component")
    since = candidate.first_seen.astimezone(UTC).strftime("%H:%M UTC")
    return (
        f"{d.get('name', 'A component')} ({kind}, {d.get('address', 'no address')}) stopped "
        f"answering at {since}: {d.get('detail', '')}"
    )


def probe_info(candidate: Candidate) -> dict[str, object] | None:
    """What an incident keeps of a component-down candidate: how the console words it and how
    recovery finds its incident again. None for any other kind."""
    if candidate.kind != "unreachable":
        return None
    d = candidate.details
    return {
        "kind": "component_down",
        "component": candidate.component,
        "component_id": d.get("component_id"),
        "name": d.get("name"),
        "type": d.get("type"),
        "address": d.get("address"),
        "detail": d.get("detail"),
        "down_since": candidate.first_seen.isoformat(),
    }


def summary(candidate: Candidate, plan: Plan) -> str:
    """The incident's one-line summary, from what was seen (5 to 255 characters)."""
    d = candidate.details
    where = candidate.component or plan.entity or "unknown component"
    if candidate.kind == "rule_match":
        last = readable(candidate.evidence[-1].line) if candidate.evidence else ""
        text = f"{candidate.rule_code} on {candidate.entity}: {last}"
    elif candidate.kind == "new_error_type":
        shown = d.get("template") or readable(candidate.evidence[0].line)
        text = f"New error type on {where}: {shown}"
    elif candidate.kind == "rate_spike":
        text = (
            f"Error rate {d.get('errors_per_minute')}/min on {where}, "
            f"usually {d.get('baseline_per_minute')}/min"
        )
    elif candidate.kind == "silence":
        text = f"{where} has sent nothing for {d.get('silent_seconds')} s"
    elif candidate.kind == "unreachable":
        text = unreachable_text(candidate)
    elif candidate.kind == "db_slow":
        text = slow_text(d)
    elif candidate.kind == "db_pool":
        text = pool_text(d)
    else:
        text = f"{candidate.entity} missed its expected load ({d.get('late_minutes')} min late)"
    if plan.rule_code == STORM:
        text = f"Many unknown faults on {plan.entity}; latest: {text}"
    text = " ".join(text.split())
    return (text if len(text) >= 5 else f"{text} (unknown fault)")[:255]
