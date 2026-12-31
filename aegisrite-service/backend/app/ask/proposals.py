"""Changes Ask Aegis proposes to an environment's map draft (story C-11).

The model writes loosely: boxes by name or id, settings as it remembers them. Each proposal is
checked here against the map it was made for and kept only in a concrete form the Admin can
apply as it is: names resolved to ids, new boxes given an id and a free place, settings limited
to the type's own non-secret ones, and the result checked as a map document. A proposal that
doesn't hold is dropped, with a note saying why. Nothing here touches the database: the Admin
applies a proposal through the API, to the draft only; saving stays theirs.

What the model may write, per change:

    {"op": "add_box", "type": "backend", "name": "Backend", "values": {...},
     "connect_to": "Aegis", "label": "Reads the logs"}
    {"op": "set_values", "box": "Loki (DEV)", "values": {"selector": "{job=\\"rite-sync\\"}"}}
    {"op": "place_log_name", "box": "Backend", "log_name": "ritesync-scheduler"}
    {"op": "connect", "a": "Frontend", "b": "Backend", "label": "Calls the API"}
"""

import copy
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError

from app.integrations.document import (
    CANVAS_HEIGHT,
    CANVAS_WIDTH,
    DocumentError,
    MapDocument,
    check_document,
)
from app.integrations.types import AEGIS, TYPES, ComponentType

OPS = ("add_box", "set_values", "place_log_name", "connect")
LOG_NAMES = "components"
MAX_PROPOSALS = 3
MAX_CHANGES = 12
NEAR = 90  # a new box is placed this far, at least, from every other


class ProposalError(ValueError):
    """A change that can't be made to this map."""


@dataclass
class Checked:
    proposals: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _find(document: Mapping[str, Any], ref: Any) -> dict[str, Any]:
    """A box by its id, else by its name (any case)."""
    wanted = str(ref or "").strip()
    components: list[dict[str, Any]] = document["components"]
    for component in components:
        if component["id"] == wanted:
            return component
    for component in components:
        if component["name"].strip().lower() == wanted.lower():
            return component
    raise ProposalError(f"there is no box {wanted!r} on the map")


def _settings(component_type: ComponentType, raw: Any) -> tuple[dict[str, Any], list[str]]:
    """The type's own non-secret settings from what the model wrote; the rest is left out."""
    kept: dict[str, Any] = {}
    left: list[str] = []
    for key, value in (raw if isinstance(raw, dict) else {}).items():
        spec = component_type.spec(str(key))
        if spec is None:
            left.append(f"{key} (not a setting of {component_type.name})")
        elif spec.kind == "secret":
            left.append(f"{spec.label} (a secret: the Admin types it)")
        else:
            kept[spec.key] = value
    return kept, left


def _free_place(document: Mapping[str, Any]) -> tuple[int, int]:
    taken = [(c["x"], c["y"]) for c in document["components"]]
    for y in range(110, CANVAS_HEIGHT - 60, 120):
        for x in range(120, CANVAS_WIDTH - 60, 140):
            if all(abs(x - tx) >= NEAR or abs(y - ty) >= NEAR for tx, ty in taken):
                return x, y
    return CANVAS_WIDTH // 2, CANVAS_HEIGHT - 60


def apply_changes(document: Mapping[str, Any], changes: list[dict[str, Any]]) -> dict[str, Any]:
    """The document with concrete changes made (ids and places already chosen). Raises
    ProposalError when one no longer fits, for example a box removed since."""
    doc: dict[str, Any] = copy.deepcopy(dict(document))
    for change in changes:
        op = change["op"]
        if op == "add_box":
            if any(c["id"] == change["id"] for c in doc["components"]):
                raise ProposalError(f"{change['name']} is already on the map")
            doc["components"].append(
                {
                    "id": change["id"],
                    "type": change["type"],
                    "name": change["name"],
                    "x": change["x"],
                    "y": change["y"],
                    "values": dict(change["values"]),
                }
            )
        elif op == "set_values":
            box = _find(doc, change["box"])
            box["values"] = {**box["values"], **change["values"]}
        elif op == "place_log_name":
            box = _find(doc, change["box"])
            names = list(box["values"].get(LOG_NAMES) or [])
            if change["log_name"] not in names:
                box["values"] = {**box["values"], LOG_NAMES: [*names, change["log_name"]]}
        elif op == "connect":
            a, b = _find(doc, change["a"])["id"], _find(doc, change["b"])["id"]
            if not any({link["a"], link["b"]} == {a, b} for link in doc["links"]):
                doc["links"].append({"id": change["id"], "a": a, "b": b, "label": change["label"]})
        else:
            raise ProposalError(f"unknown change {op!r}")
    return doc


def _concrete(
    document: dict[str, Any], change: Mapping[str, Any]
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """One change as the model wrote it, made concrete against the document so far: the
    concrete changes, a line each for the Admin, and what was left out."""
    op = str(change.get("op") or "")
    if op == "add_box":
        component_type = TYPES.get(str(change.get("type") or ""))
        if component_type is None or component_type.key == AEGIS:
            raise ProposalError(f"no box type {change.get('type')!r}")
        name = str(change.get("name") or component_type.name).strip()[:80]
        values, left = _settings(component_type, change.get("values"))
        x, y = _free_place(document)
        added = {
            "op": "add_box",
            "id": _new_id("c"),
            "type": component_type.key,
            "name": name,
            "x": x,
            "y": y,
            "values": values,
        }
        out, said = [added], [f"Add {component_type.name} “{name}”"]
        if change.get("connect_to"):
            to = _find(document, change["connect_to"])
            label = str(change.get("label") or "Connected").strip()[:120]
            out.append(
                {
                    "op": "connect",
                    "id": _new_id("l"),
                    "a": added["id"],
                    "b": to["id"],
                    "label": label,
                }
            )
            said.append(f"Connect {name} and {to['name']} (“{label}”)")
        return out, said, left
    if op == "set_values":
        box = _find(document, change.get("box"))
        values, left = _settings(TYPES[box["type"]], change.get("values"))
        if not values:
            raise ProposalError(f"nothing to set on {box['name']}")
        labels = [spec.label for key in values if (spec := TYPES[box["type"]].spec(key))]
        return (
            [{"op": "set_values", "box": box["id"], "values": values}],
            [f"Set {', '.join(labels)} on {box['name']}"],
            left,
        )
    if op == "place_log_name":
        box = _find(document, change.get("box"))
        if TYPES[box["type"]].spec(LOG_NAMES) is None:
            raise ProposalError(f"{box['name']} has no log names")
        name = str(change.get("log_name") or "").strip()[:200]
        if not name:
            raise ProposalError("no log name given")
        return (
            [{"op": "place_log_name", "box": box["id"], "log_name": name}],
            [f"Place the log name {name} on {box['name']}"],
            [],
        )
    if op == "connect":
        a = _find(document, change.get("a") or change.get("from"))
        b = _find(document, change.get("b") or change.get("to"))
        label = str(change.get("label") or "Connected").strip()[:120]
        return (
            [{"op": "connect", "id": _new_id("l"), "a": a["id"], "b": b["id"], "label": label}],
            [f"Connect {a['name']} and {b['name']} (“{label}”)"],
            [],
        )
    raise ProposalError(f"unknown change {op!r}; the changes are {', '.join(OPS)}")


def check_proposals(raw: Any, document: Mapping[str, Any]) -> Checked:
    """The model's proposals, each made concrete and checked against `document` (the draft, or
    the saved map when there is no draft). At most MAX_PROPOSALS, of MAX_CHANGES each."""
    checked = Checked()
    for n, proposal in enumerate((raw if isinstance(raw, list) else [])[:MAX_PROPOSALS], 1):
        if not isinstance(proposal, dict):
            continue
        label = str(proposal.get("label") or f"Proposal {n}").strip()[:80]
        working: dict[str, Any] = copy.deepcopy(dict(document))
        changes: list[dict[str, Any]] = []
        summary: list[str] = []
        left_out: list[str] = []
        try:
            for change in list(proposal.get("changes") or [])[:MAX_CHANGES]:
                if not isinstance(change, dict):
                    raise ProposalError("a change isn't an object")
                concrete, said, left = _concrete(working, change)
                working = apply_changes(working, concrete)
                changes += concrete
                summary += said
                left_out += left
            if not changes:
                raise ProposalError("it changes nothing")
            check_document(MapDocument.model_validate(working))
        except ProposalError as exc:
            checked.notes.append(f"“{label}” was left out: {exc}")
            continue
        except DocumentError as exc:
            problems = "; ".join(dict.fromkeys(exc.problems))
            checked.notes.append(f"“{label}” was left out: {problems}")
            continue
        except ValidationError as exc:
            invalid = "; ".join(e["msg"] for e in exc.errors()[:3])
            checked.notes.append(f"“{label}” was left out: {invalid}")
            continue
        entry: dict[str, Any] = {"label": label, "changes": changes, "summary": summary}
        if left_out:
            entry["left_out"] = left_out
        checked.proposals.append(entry)
    return checked
