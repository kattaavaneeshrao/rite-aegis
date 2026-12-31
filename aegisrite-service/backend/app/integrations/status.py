"""A status for every component on a saved System Map, from what Aegis actually sees (story M-03,
system-map-design.md section 5). Pure functions; api/v1/maps.py gathers the inputs.

- Monitored systems (frontend, backend, application service, database, Kafka, SFTP, external
  system): Down with a Critical incident open on them, or while their probe gets no answer
  (story M-07); Degraded with any other open incident, or when one of their log components has
  gone silent; Connected when one of their components logged in the last day, or their probe
  answers; otherwise Not monitored. A test passed when the map was saved isn't a live signal.
- Loki: from the signals service's connector to it.
- Aegis: from its agents' heartbeats; its knowledge base: from its health check.
- Every other integration: Connected while its last saved test passed; Not monitored without
  one.

An incident belongs to a component when its rule is one of the component's, or, for an
unclassified anomaly (U01, U02), when its evidence came from one of the component's log
components or from its probe (`map/<component id>`). Suspected incidents don't count until
someone confirms them. Aegis never calls something healthy that it can't see.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from app.integrations.boxes import probe_component
from app.integrations.types import AEGIS, TYPES, needs_connection_test
from app.services.system_health import Service

Status = Literal["connected", "degraded", "down", "not_monitored"]
RANK: dict[Status, int] = {"not_monitored": 0, "connected": 1, "degraded": 2, "down": 3}
SOURCE: dict[str, Status] = {
    "up": "connected",
    "starting": "connected",
    "degraded": "degraded",
    "down": "down",
}


@dataclass(frozen=True)
class OpenIncident:
    id: str
    rule_id: str
    priority: str
    title: str
    # The log components its evidence came from.
    components: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ComponentStatus:
    status: Status
    reasons: list[str] = field(default_factory=list)
    incident_ids: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ProbeSeen:
    """A component's last probe, only while it is current (not older than a few intervals)."""

    ok: bool
    detail: str
    failing_since: datetime | None = None


def _belongs(incident: OpenIncident, component_id: str, values: Mapping[str, Any]) -> bool:
    if incident.rule_id in values.get("rules", []):
        return True
    mine = {*values.get("components", []), probe_component(component_id)}
    return incident.rule_id.startswith("U") and bool(incident.components & mine)


def component_statuses(
    body: Mapping[str, Any],
    *,
    incidents: list[OpenIncident],
    logged: set[str],
    silent: set[str],
    agents: Mapping[str, str],
    source: Service | None,
    tests: Mapping[str, Mapping[str, Any]],
    probes: Mapping[str, ProbeSeen] | None = None,
    kb: ProbeSeen | None = None,
) -> dict[str, ComponentStatus]:
    """`logged`: log components with a line in the last day; `silent`: those that usually log at
    this hour and haven't; `agents`: deployed agents' names and status; `source`: the log source
    as the signals service last reported it; `tests`: the saved map's last test per component
    (for integrations); `probes`: monitored components' current probes; `kb`: whether Aegis's
    own knowledge base answers."""
    probes = probes or {}
    found: dict[str, ComponentStatus] = {}
    for component in body.get("components", []):
        cid, values = component["id"], component.get("values", {})
        test = tests.get(cid)
        if component["type"] == AEGIS:
            behind = sorted(name for name, status in agents.items() if status == "degraded")
            modelless = sorted(name for name, status in agents.items() if status == "no_model")
            status: Status = (
                "degraded" if behind or modelless else "connected" if agents else "not_monitored"
            )
            found[cid] = ComponentStatus(
                status,
                [f"{name}: no heartbeat lately" for name in behind]
                + [f"{name}: no AI model; only its fallback decides" for name in modelless],
            )
        elif component["type"] == "kb":
            if kb is None:
                found[cid] = ComponentStatus("not_monitored", ["Not checked"])
            else:
                found[cid] = ComponentStatus("connected" if kb.ok else "down", [kb.detail])
        elif component["type"] == "loki":
            if source is None:
                found[cid] = ComponentStatus(
                    "not_monitored", ["The signals service isn't reading it yet"]
                )
            else:
                mapped = SOURCE.get(source.state, "not_monitored")
                found[cid] = ComponentStatus(
                    mapped, [] if mapped == "connected" else [source.detail]
                )
        elif TYPES[component["type"]].group == "monitored":
            mine = [i for i in incidents if _belongs(i, cid, values)]
            quiet = sorted(silent & set(values.get("components", [])))
            probe = probes.get(cid)
            reasons = [f"{i.priority.capitalize()}: {i.title}" for i in mine]
            reasons += [f"{name} has gone silent" for name in quiet]
            if probe is not None and not probe.ok:
                since = f" since {probe.failing_since:%H:%M} UTC" if probe.failing_since else ""
                reasons.append(f"Not answering{since}: {probe.detail}")
            if any(i.priority == "CRITICAL" for i in mine) or (probe and not probe.ok):
                status = "down"
            elif mine or quiet:
                status = "degraded"
            elif logged & set(values.get("components", [])) or (probe and probe.ok):
                status = "connected"
                if probe and probe.ok:
                    reasons = [f"Answers its probe: {probe.detail}"]
            else:
                status = "not_monitored"
                if values.get("components"):
                    reasons = ["No lines in a day"]
                elif needs_connection_test(TYPES[component["type"]], values):
                    reasons = ["Waiting for its first probe"]
                else:
                    reasons = ["Aegis has no signal for it"]
            found[cid] = ComponentStatus(status, reasons, [i.id for i in mine])
        elif test and test.get("ok"):
            found[cid] = ComponentStatus(
                "connected", [f"Last test passed: {test.get('detail', '')}"]
            )
        else:
            found[cid] = ComponentStatus("not_monitored", ["Not tested"])
    return found


def link_statuses(
    body: Mapping[str, Any], statuses: Mapping[str, ComponentStatus]
) -> dict[str, Status]:
    """A link is as bad as the worse end Aegis can see; not monitored when it sees neither."""
    found: dict[str, Status] = {}
    for link in body.get("links", []):
        seen = [
            s
            for s in (statuses[link["a"]].status, statuses[link["b"]].status)
            if s != "not_monitored"
        ]
        found[link["id"]] = max(seen, key=RANK.__getitem__) if seen else "not_monitored"
    return found
