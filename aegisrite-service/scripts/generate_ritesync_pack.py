"""Generate the RiteSync seed knowledge from the Sentinel engine's catalog and runbook.

    python scripts/generate_ritesync_pack.py <path to RiteSync/ops/dashboard/sentinel>

Reads `catalog.py` (faults F01-F37, actions A01-A20) and `runbook.py` (plain-English meaning and
standard fix per fault) and writes:

    packs/ritesync/knowledge/catalog/faults/<id>.json    one CatalogItem per fault
    packs/ritesync/knowledge/catalog/actions/<id>.json   one CatalogItem per action
    packs/ritesync/knowledge/runbooks/fault-runbook.md   one heading-structured runbook

The output is committed; rerun only when the Sentinel catalog changes.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

OUT = Path(__file__).resolve().parents[1] / "packs" / "ritesync" / "knowledge"


def load(path: Path, name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    if not spec or not spec.loader:
        raise RuntimeError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod  # dataclasses resolve their own module through sys.modules
    spec.loader.exec_module(mod)
    return mod


# Written by hand into the committed catalog, not by Sentinel: a fault's rule (decision G5).
# Regenerating keeps them.
HAND_WRITTEN = ("action", "detection")


def write_json(path: Path, data: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file():
        existing = json.loads(path.read_text(encoding="utf-8"))
        data = {**data, **{key: existing[key] for key in HAND_WRITTEN if key in existing}}
    text = json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    path.write_text(text, encoding="utf-8", newline="\n")  # LF on every platform


def main(src: Path) -> None:
    catalog = load(src / "catalog.py", "sentinel_catalog")
    runbook = load(src / "runbook.py", "sentinel_runbook")
    guide: dict[str, tuple[str, str]] = runbook.GUIDE

    for fid, f in sorted(catalog.FAULTS.items()):
        meaning, fix = guide.get(fid, ("", ""))
        write_json(
            OUT / "catalog" / "faults" / f"{fid}.json",
            {
                "kind": "fault",
                "item_id": fid,
                "title": f.title,
                "component": f.component,
                "tier": f.default_tier,
                "severity": f.severity,
                "source": f.source,
                "description": meaning or None,
                "usual_fix": fix or None,
                "attributes": {"implemented": bool(f.implemented), "allowed_tiers": ", ".join(f.tiers)},
            },
        )
    for aid, a in sorted(catalog.ACTIONS.items()):
        write_json(
            OUT / "catalog" / "actions" / f"{aid}.json",
            {
                "kind": "action",
                "item_id": aid,
                "title": a.title,
                "tier": a.default_tier,
                "attributes": {"protective": bool(a.protective), "implemented": bool(a.implemented)},
            },
        )

    lines = [
        "---",
        "title: RiteSync fault runbook",
        "component_ids: [ritesync]",
        "---",
        "# RiteSync fault runbook",
        "",
        "What each fault Aegis can detect means, and the standard fix. Tiers: auto (Aegis fixes it), "
        "approve (a person approves first), human (a person fixes it), inform and investigate (a person looks).",
        "",
    ]
    for fid, f in sorted(catalog.FAULTS.items()):
        meaning, fix = guide.get(fid, ("", ""))
        if not meaning:
            continue
        lines += [
            f"## {fid} {f.title}",
            "",
            f"Component: {f.component}. Default tier: {f.default_tier}. Severity: {f.severity}.",
            "",
            f"What it means. {meaning}",
            "",
            f"Standard fix. {fix}",
            "",
        ]
    path = OUT / "runbooks" / "fault-runbook.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8", newline="\n")
    print(f"wrote {len(catalog.FAULTS)} faults, {len(catalog.ACTIONS)} actions and the runbook to {OUT}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(Path(sys.argv[1]))
