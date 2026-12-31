"""Finding the boxes on a saved System Map that an incident or an action is about (stories
M-08, M-09). Pure functions over a map's body.

- `box_of`: the monitored box an incident belongs to: by its log name, by its probe
  (`map/<id>`), then by its rule.
- `affected_boxes`: the boxes an action changes, from the kinds it `affects`. An Application
  service counts as whatever it covers (its backend, its frontend, its database), so an action on
  "the backend" finds it in a product drawn as one box. The incident's own box comes first, and
  alone, when it is of a kind the action changes.
"""

from collections.abc import Iterable, Mapping
from typing import Any

from app.integrations.types import TYPES


def probe_component(component_id: str) -> str:
    """How a probe's evidence names the component, so an incident finds its box again."""
    return f"map/{component_id}"


def evidence_component(diagnostic_pack: Mapping[str, Any] | None) -> str | None:
    """The component an incident's first evidence line came from."""
    evidence = (diagnostic_pack or {}).get("evidence")
    for line in evidence if isinstance(evidence, list) else []:
        if isinstance(line, dict) and line.get("component"):
            return str(line["component"])
    return None


def _monitored(body: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [
        dict(c)
        for c in body.get("components", [])
        if TYPES.get(c["type"]) is not None and TYPES[c["type"]].group == "monitored"
    ]


def box_of(
    body: Mapping[str, Any], *, component: str | None, rule: str | None
) -> dict[str, Any] | None:
    boxes = _monitored(body)
    if component:
        for box in boxes:
            if component in box.get("values", {}).get("components", []):
                return box
            if component == probe_component(str(box["id"])):
                return box
    if rule:
        for box in boxes:
            if rule in box.get("values", {}).get("rules", []):
                return box
    return None


def kinds_of(box: Mapping[str, Any]) -> set[str]:
    """The kinds a box stands for: its own type, and for an Application service what it covers."""
    kinds = {str(box["type"])}
    if box["type"] == "app":
        covers = str(box.get("values", {}).get("covers", "Frontend and backend")).lower()
        kinds |= {kind for kind in ("frontend", "backend", "database") if kind in covers}
    return kinds


def affected_boxes(
    body: Mapping[str, Any],
    affects: Iterable[str],
    *,
    component: str | None = None,
    rule: str | None = None,
) -> list[str]:
    """The names of the boxes the action changes: the incident's own box if it is of one of
    those kinds, else every box that is. Empty when the map has none."""
    wanted = set(affects)
    own = box_of(body, component=component, rule=rule)
    if own is not None and kinds_of(own) & wanted:
        return [str(own["name"])]
    return [str(box["name"]) for box in _monitored(body) if kinds_of(box) & wanted]


# --- Diagnose's scope (Aegis v2 B3) ---

ORIGIN = "origin"


def scope_boxes(
    body: Mapping[str, Any], *, component: str | None, rule: str | None
) -> list[dict[str, str]]:
    """The boxes an incident touches, from the map's links: its own box first (relation
    `origin`), then every monitored box linked to it directly (relation `linked`, with the
    link's label when it has one, say `linked (Reads from)`). Empty when the incident belongs to
    no box. Pure code over the saved map; no model."""
    own = box_of(body, component=component, rule=rule)
    if own is None:
        return []
    found = [_scope_entry(own, ORIGIN)]
    seen = {str(own["id"])}
    monitored = {str(box["id"]): box for box in _monitored(body)}
    for link in body.get("links", []):
        ends = (str(link.get("a")), str(link.get("b")))
        if str(own["id"]) not in ends:
            continue
        other = ends[1] if ends[0] == str(own["id"]) else ends[0]
        box = monitored.get(other)
        if box is None or other in seen:
            continue
        seen.add(other)
        label = str(link.get("label") or "").strip()
        found.append(_scope_entry(box, f"linked ({label})" if label else "linked"))
    return found


def _scope_entry(box: Mapping[str, Any], relation: str) -> dict[str, str]:
    return {
        "box_id": str(box["id"]),
        "name": str(box["name"]),
        "kind": str(box["type"]),
        "relation": relation,
    }
