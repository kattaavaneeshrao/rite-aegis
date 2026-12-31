"""A System Map as a document: components and links (system-map-design.md, sections 1 to 3).

Pure functions, no database: checking a document an Admin sends, deciding which components
changed since the saved version, whether a Test connection result still counts, and what stops
a draft from being saved.

A document:

    {"components": [{"id": "c-1a2b", "type": "loki", "name": "Loki (DEV)", "x": 900, "y": 120,
                     "values": {"url": "https://...", "selector": "{job=\\"rite-sync\\"}"}}],
     "links": [{"id": "l-3c4d", "a": "c-1a2b", "b": "aegis", "label": "Reads the logs"}]}

Secrets are never in it: they are set one at a time and kept encrypted beside the map.
"""

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.integrations.addresses import check_host, check_url
from app.integrations.types import (
    AEGIS,
    NEEDS,
    TYPES,
    ComponentType,
    clean_values,
    missing,
    needs_connection_test,
    shown,
)

ID_PATTERN = r"^[a-z0-9][a-z0-9-]{0,39}$"
CANVAS_WIDTH, CANVAS_HEIGHT = 1280, 690


class ComponentIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=ID_PATTERN)
    type: str = Field(max_length=32)
    name: str = Field(min_length=1, max_length=80)
    x: int = Field(ge=0, le=CANVAS_WIDTH)
    y: int = Field(ge=0, le=CANVAS_HEIGHT)
    values: dict[str, Any] = Field(default_factory=dict)


class LinkIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=ID_PATTERN)
    a: str = Field(pattern=ID_PATTERN)
    b: str = Field(pattern=ID_PATTERN)
    label: str = Field(min_length=1, max_length=120)


class MapDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")

    components: list[ComponentIn] = Field(max_length=200)
    links: list[LinkIn] = Field(default_factory=list, max_length=500)


class DocumentError(ValueError):
    """The document can't be stored: every problem, for the 422."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


def empty_document() -> dict[str, Any]:
    """A new environment's map: only Aegis, in the middle."""
    return {
        "components": [
            {
                "id": AEGIS,
                "type": AEGIS,
                "name": "Aegis",
                "x": CANVAS_WIDTH // 2,
                "y": CANVAS_HEIGHT // 2,
                "values": {},
            }
        ],
        "links": [],
    }


def check_document(document: MapDocument) -> dict[str, Any]:
    """The document as stored (values typed), or DocumentError naming every structural problem.
    An unsafe address is kept and reported by `blockers`, so a draft can hold half-typed work."""
    problems: list[str] = []
    ids = [c.id for c in document.components]
    if len(set(ids)) != len(ids):
        problems.append("component ids must be unique")
    aegis = [c for c in document.components if c.type == AEGIS]
    if len(aegis) != 1 or aegis[0].id != AEGIS:
        problems.append("the map has exactly one Aegis component, with id 'aegis'")
    components: list[dict[str, Any]] = []
    for component in document.components:
        component_type = TYPES.get(component.type)
        if component_type is None:
            problems.append(f"{component.name}: unknown component type {component.type!r}")
            continue
        if (
            component_type.singleton
            and sum(c.type == component.type for c in document.components) > 1
        ):
            problems.append(f"a map has at most one {component_type.name}")
        values, value_problems = clean_values(component_type, component.values)
        problems += [f"{component.name}: {p}" for p in value_problems]
        if str(values.get("api_key_header", "")).strip().lower() == "authorization":
            # Every action call's Authorization carries Aegis's signed token (story M-06).
            problems.append(f"{component.name}: the API key can't go in Authorization")
        for who, where in (("owner", "owner_contact"), ("default_owner", "default_owner_contact")):
            if bool(values.get(who)) != bool(values.get(where)):
                # Routing needs both: whom, and how to reach them (story M-08).
                problems.append(f"{component.name}: give both the owner and their contact")
        components.append({**component.model_dump(), "values": values})
    known = set(ids)
    pairs: set[frozenset[str]] = set()
    links: list[dict[str, Any]] = []
    for link in document.links:
        if link.a not in known or link.b not in known:
            problems.append(f"link {link.label!r}: connects a component that isn't on the map")
        elif link.a == link.b:
            problems.append(f"link {link.label!r}: a component can't connect to itself")
        elif frozenset((link.a, link.b)) in pairs:
            problems.append(f"link {link.label!r}: these two components are already connected")
        pairs.add(frozenset((link.a, link.b)))
        links.append(link.model_dump())
    if len({link["id"] for link in links}) != len(links):
        problems.append("link ids must be unique")
    if problems:
        raise DocumentError(problems)
    return {"components": components, "links": links}


def address_problems(component_type: ComponentType, values: Mapping[str, Any]) -> list[str]:
    found: list[str] = []
    for spec in component_type.fields:
        value = values.get(spec.key)
        if not value or not shown(spec, dict(values)):
            continue
        if spec.kind == "url":
            problem = check_url(str(value))
        elif spec.key == "host":
            problem = check_host(str(value))
        else:
            continue
        if problem:
            found.append(f"{spec.label}: {problem}")
    return found


# A component's secrets as the draft sees them: field -> a marker that changes whenever the
# secret does ("live:<set_at>", "draft:<set_at>"), or None when cleared or never set.
SecretState = Mapping[str, str | None]


def fingerprint(component: Mapping[str, Any], secrets: SecretState) -> str:
    """Everything a connection test depends on. A test counts only while this is unchanged."""
    material = {
        "type": component["type"],
        "values": component.get("values", {}),
        "secrets": {k: v for k, v in sorted(secrets.items()) if v},
    }
    return hashlib.sha256(json.dumps(material, sort_keys=True, default=str).encode()).hexdigest()


@dataclass(frozen=True)
class ComponentCheck:
    id: str
    name: str
    changed: bool
    missing: list[str]
    addresses: list[str]
    test_needed: bool
    test_counts: bool
    blockers: list[str] = field(default_factory=list)


def check_component(
    component: Mapping[str, Any],
    *,
    saved: Mapping[str, Any] | None,
    secrets: SecretState,
    secrets_changed: bool,
    test: Mapping[str, Any] | None,
) -> ComponentCheck:
    """What Save needs of one component: its required settings, safe addresses, and a passing
    Test connection if its settings changed since the saved version."""
    component_type = TYPES[component["type"]]
    values = component.get("values", {})
    changed = (
        saved is None
        or saved.get("type") != component["type"]
        or saved.get("values", {}) != values
        or secrets_changed
    )
    secrets_set = {key for key, state in secrets.items() if state}
    lacking = missing(component_type, values, secrets_set)
    addresses = address_problems(component_type, values)
    counts = bool(
        test and test.get("ok") and test.get("fingerprint") == fingerprint(component, secrets)
    )
    test_needed = changed and needs_connection_test(component_type, values)
    blockers = [f"{component['name']}: fill in {', '.join(lacking)}"] if lacking else []
    blockers += [f"{component['name']}: {problem}" for problem in addresses]
    if test_needed and not counts:
        blockers.append(f"{component['name']}: test the connection")
    return ComponentCheck(
        id=component["id"],
        name=component["name"],
        changed=changed,
        missing=lacking,
        addresses=addresses,
        test_needed=test_needed,
        test_counts=counts,
        blockers=blockers,
    )


def readiness(document: Mapping[str, Any]) -> list[dict[str, Any]]:
    """What Aegis needs in this environment, and which component gives it (None when missing)."""
    by_need: dict[str, list[str]] = {}
    for component in document.get("components", []):
        need = TYPES[component["type"]].need
        if need:
            by_need.setdefault(need, []).append(component["name"])
    return [
        {"need": need, "label": label, "without": without, "given_by": by_need.get(need, [])}
        for need, label, without in NEEDS
    ]


def changes(saved: Mapping[str, Any] | None, draft: Mapping[str, Any]) -> list[str]:
    """What saving the draft changes, in words, for the Save dialog and the audit ledger."""
    before = {c["id"]: c for c in (saved or {}).get("components", [])}
    after = {c["id"]: c for c in draft.get("components", [])}
    said: list[str] = []
    said += [f"{c['name']}: added" for i, c in after.items() if i not in before]
    said += [f"{c['name']}: removed" for i, c in before.items() if i not in after]
    for i, c in after.items():
        old = before.get(i)
        if old is None:
            continue
        if old["name"] != c["name"]:
            said.append(f"{old['name']}: renamed to {c['name']}")
        if old.get("values") != c.get("values"):
            keys = sorted(
                k
                for k in {*old.get("values", {}), *c.get("values", {})}
                if old.get("values", {}).get(k) != c.get("values", {}).get(k)
            )
            said.append(f"{c['name']}: {', '.join(keys)} changed")
        if (old["x"], old["y"]) != (c["x"], c["y"]):
            said.append(f"{c['name']}: moved")
    links_before = {link["id"]: link for link in (saved or {}).get("links", [])}
    links_after = {link["id"]: link for link in draft.get("links", [])}
    said += [
        f"connection {link['label']!r}: added"
        for i, link in links_after.items()
        if i not in links_before
    ]
    said += [
        f"connection {link['label']!r}: removed"
        for i, link in links_before.items()
        if i not in links_after
    ]
    return said
