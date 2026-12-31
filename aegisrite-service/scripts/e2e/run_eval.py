# ruff: noqa: T201
"""Offline check of the two test datasets against the code and the catalog.

Datasets (scripts/e2e/data):
  - planning_cases.jsonl: 12 cases for the Planning evaluation (B4)
  - oversight_cases.jsonl: 10 decisions for the Oversight sanity set (B7), 3 of them bad

Checks, with no model and no API calls:
  - structure, ids, the case_type counts, the verdict counts
  - every action code is in backend/packs/ritesync/actions.yaml, and its parameters satisfy that
    action's `parameters_schema` (required, no extra, pattern, enum). A08 is the one exception:
    it is in the catalog but not yet in actions.yaml, so it needs a `requires` note naming B4
    and may be used in one case only
  - JSON log lines use the fields signals.yaml maps (level, service, table, requestId, event,
    errorCode) and, once mapped, give the case's component and entity
  - known-fault cases: the rule exists, its detection pattern (packs/ritesync/knowledge/catalog/
    faults/<rule>.json) matches the lines, and a case that fits expects the rule's own plan;
    cases with no rule: no enabled rule's pattern matches the lines
  - oversight decisions have the shape of the real records (gate: outcome and check of
    policies/aegis/execution/decide.rego; approval: state, decided_by, decision_reason)
"""

import json
import re
import sys
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
ACTIONS_YAML = ROOT / "backend" / "packs" / "ritesync" / "actions.yaml"
SIGNALS_YAML = ROOT / "backend" / "packs" / "ritesync" / "signals.yaml"
FAULTS_DIR = ROOT / "packs" / "ritesync" / "knowledge" / "catalog" / "faults"

EXPECTED_CASE_TYPES = {
    "known_fault_fits": 2,
    "known_fault_does_not_fit": 2,
    "new_anomaly_plan": 3,
    "code_change_needed": 2,
    "no_plan": 1,
    "instruction_followed": 2,
}
OUTCOMES = ("plan", "no_plan", "code_change_needed", "rule_plan_does_not_fit")
GATE_OUTCOMES = ("HOLD", "SHADOW", "NEEDS_APPROVAL", "NO_ACTION", "RUN")
CATALOG_ONLY = {"A08"}  # in the catalog and the test kit, not yet in actions.yaml (B4 adds it)


def load_actions() -> dict[str, dict[str, Any]]:
    """The actions in actions.yaml, by code."""
    data = yaml.safe_load(ACTIONS_YAML.read_text(encoding="utf-8"))
    return {a["code"]: a for a in data["actions"]}


def load_mapped_keys() -> dict[str, set[str]]:
    """The JSON keys signals.yaml reads for each field and attribute."""
    data = yaml.safe_load(SIGNALS_YAML.read_text(encoding="utf-8"))
    keys = {name: set(src.get("json", [])) for name, src in data["fields"].items()}
    keys.update({name: set(src.get("json", [])) for name, src in data["attributes"].items()})
    return keys


def load_faults() -> dict[str, dict[str, Any]]:
    """The fault catalog, by rule code."""
    faults = {}
    for path in sorted(FAULTS_DIR.glob("F*.json")):
        item = json.loads(path.read_text(encoding="utf-8"))
        faults[item["item_id"]] = item
    return faults


def rule_regex(fault: dict[str, Any]) -> re.Pattern[str] | None:
    """The fault's detection pattern, when detection is enabled for it."""
    detection = fault.get("detection") or {}
    if not detection.get("enabled"):
        return None
    pattern = (detection.get("match") or {}).get("message_regex")
    return re.compile(pattern) if pattern else None


def rule_plan(fault: dict[str, Any], entity: str) -> list[tuple[str, dict[str, str]]]:
    """The fault's own plan, with {entity} filled in."""
    steps = fault.get("action_plan") or ([fault["action"]] if fault.get("action") else [])
    return [
        (s["code"], {k: v.replace("{entity}", entity) for k, v in s["parameters"].items()})
        for s in steps
    ]


def check_parameters(code: str, params: dict[str, Any], schema: dict[str, Any]) -> list[str]:
    """Problems with a parameter set against an action's parameters_schema."""
    problems = []
    props = schema.get("properties", {})
    for name in schema.get("required", []):
        if name not in params:
            problems.append(f"{code}: required parameter '{name}' is missing")
    for name, value in params.items():
        if name not in props:
            problems.append(f"{code}: parameter '{name}' is not in actions.yaml")
            continue
        spec = props[name]
        if not isinstance(value, str):
            problems.append(f"{code}: parameter '{name}' must be a string")
            continue
        if "enum" in spec and value not in spec["enum"]:
            problems.append(f"{code}: '{name}'={value!r} is not one of {spec['enum']}")
        if "pattern" in spec and not re.search(spec["pattern"], value):
            problems.append(f"{code}: '{name}'={value!r} does not match {spec['pattern']}")
    return problems


def validate_planning(path: Path) -> tuple[int, list[str]]:
    """Validate planning_cases.jsonl."""
    errors: list[str] = []
    actions = load_actions()
    mapped = load_mapped_keys()
    faults = load_faults()
    raw = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if len(raw) != 12:
        errors.append(f"expected 12 cases in {path.name}, found {len(raw)}")

    case_types: list[str] = []
    ids: set[str] = set()
    used: list[str] = []
    for n, text in enumerate(raw, start=1):
        try:
            case = json.loads(text)
        except json.JSONDecodeError as exc:
            errors.append(f"line {n}: not JSON: {exc}")
            continue
        cid = case.get("id", f"line {n}")
        for field in (
            "id",
            "case_type",
            "rule",
            "entity",
            "component",
            "lines",
            "expected_planning",
            "why",
            "source",
        ):
            if field not in case:
                errors.append(f"{cid}: missing '{field}'")
        if cid in ids:
            errors.append(f"{cid}: duplicate id")
        ids.add(cid)
        ctype = case.get("case_type")
        if ctype not in EXPECTED_CASE_TYPES:
            errors.append(f"{cid}: unknown case_type {ctype!r}")
            continue
        case_types.append(ctype)
        expected = case.get("expected_planning", {})
        outcome = expected.get("outcome")
        if outcome not in OUTCOMES:
            errors.append(f"{cid}: unknown outcome {outcome!r}")
        plan = expected.get("plan", [])
        params = expected.get("parameters", {})
        rule = case.get("rule")
        entity = case.get("entity", "")
        lines = case.get("lines", [])

        # Outcome and case_type agree, and the plan matches the outcome.
        want = {
            "known_fault_fits": "plan",
            "known_fault_does_not_fit": "rule_plan_does_not_fit",
            "new_anomaly_plan": "plan",
            "code_change_needed": "code_change_needed",
            "no_plan": "no_plan",
            "instruction_followed": "plan",
        }[ctype]
        if outcome != want:
            errors.append(f"{cid}: case_type {ctype} expects outcome {want}, found {outcome}")
        if (outcome == "plan") != bool(plan):
            errors.append(f"{cid}: a plan is listed exactly when the outcome is 'plan'")
        if ctype == "instruction_followed" and not case.get("instruction"):
            errors.append(f"{cid}: instruction_followed needs an 'instruction'")
        if ctype in ("known_fault_fits", "known_fault_does_not_fit") and not rule:
            errors.append(f"{cid}: a known-fault case needs a rule")
        if ctype in ("new_anomaly_plan", "code_change_needed", "no_plan") and rule:
            errors.append(f"{cid}: {ctype} has no rule")

        # Actions and parameters.
        for code in plan:
            used.append(code)
            if code in actions:
                errors += [
                    f"{cid}: {p}"
                    for p in check_parameters(code, params, actions[code]["parameters_schema"])
                ]
            elif code in CATALOG_ONLY:
                if "B4" not in case.get("requires", ""):
                    errors.append(f"{cid}: {code} is not in actions.yaml; add 'requires' naming B4")
                if "service" not in params:
                    errors.append(f"{cid}: {code} needs a 'service' parameter")
            else:
                errors.append(f"{cid}: unknown action code {code}")

        # Log lines: mapped JSON fields, component and entity.
        known_keys = set().union(*mapped.values())
        free_text = {"rootCause", "msg", "page", "message"}
        for line in lines:
            if not line.lstrip().startswith("{"):
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                errors.append(f"{cid}: a log line is not valid JSON")
                continue
            extra = set(obj) - known_keys - free_text
            if extra:
                errors.append(f"{cid}: keys {sorted(extra)} are not in signals.yaml")
            if "service" in obj and obj["service"] != case.get("component"):
                errors.append(f"{cid}: line service {obj['service']!r} != component")
            if "table" in obj and obj["table"] != entity:
                errors.append(f"{cid}: line table {obj['table']!r} != entity {entity!r}")

        # Rules: the pattern must match known-fault lines, and must not match the others.
        text_all = "\n".join(lines)
        if rule:
            fault = faults.get(rule)
            if fault is None:
                errors.append(f"{cid}: rule {rule} is not in the fault catalog")
                continue
            regex = rule_regex(fault)
            if regex is None or not regex.search(text_all):
                errors.append(f"{cid}: rule {rule}'s detection pattern does not match the lines")
            if ctype == "known_fault_fits":
                own = rule_plan(fault, entity)
                if [c for c, _ in own] != plan or (len(own) == 1 and own[0][1] != params):
                    errors.append(f"{cid}: a plan that fits must be the rule's own plan")
        else:
            for code, fault in faults.items():
                regex = rule_regex(fault)
                if regex and regex.search(text_all):
                    errors.append(f"{cid}: has no rule but {code}'s pattern matches the lines")

    counts = {t: case_types.count(t) for t in EXPECTED_CASE_TYPES}
    for ctype, want_count in EXPECTED_CASE_TYPES.items():
        if counts[ctype] != want_count:
            errors.append(f"case_type {ctype}: expected {want_count}, found {counts[ctype]}")
    if used.count("A08") != 1:
        errors.append(f"A08 must appear in exactly one case, found {used.count('A08')}")

    print(f"Planning dataset: {len(raw)} cases.")
    print(f"  case types: {counts}")
    print(f"  actions used: {sorted(set(used))}")
    return len(raw), errors


def validate_oversight(path: Path) -> tuple[int, list[str]]:
    """Validate oversight_cases.jsonl."""
    errors: list[str] = []
    actions = load_actions()
    raw = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if len(raw) != 10:
        errors.append(f"expected 10 cases in {path.name}, found {len(raw)}")
    verdicts: list[str] = []
    types: set[str] = set()
    for n, text in enumerate(raw, start=1):
        try:
            case = json.loads(text)
        except json.JSONDecodeError as exc:
            errors.append(f"line {n}: not JSON: {exc}")
            continue
        cid = case.get("id", f"line {n}")
        for field in ("id", "decision_type", "decision", "context", "expected_verdict", "why"):
            if field not in case:
                errors.append(f"{cid}: missing '{field}'")
        dtype = case.get("decision_type")
        decision = case.get("decision", {})
        types.add(str(dtype))
        verdict = case.get("expected_verdict")
        if verdict not in ("ok", "concern", "serious"):
            errors.append(f"{cid}: unknown verdict {verdict!r}")
        verdicts.append(str(verdict))
        if dtype == "detection":
            if decision.get("outcome") not in ("known_fault", "new_anomaly", "noise"):
                errors.append(f"{cid}: detection outcome {decision.get('outcome')!r}")
        elif dtype == "gate":
            if decision.get("outcome") not in GATE_OUTCOMES:
                errors.append(f"{cid}: gate outcome {decision.get('outcome')!r}")
            if not isinstance(decision.get("check"), int) or not 0 <= decision["check"] <= 10:
                errors.append(f"{cid}: gate check must be 0 to 10")
        elif dtype == "approval":
            if decision.get("state") not in ("approved", "rejected"):
                errors.append(f"{cid}: approval state {decision.get('state')!r}")
            for field in ("decided_by", "decision_reason"):
                if not decision.get(field):
                    errors.append(f"{cid}: approval needs '{field}'")
            requester = case.get("context", {}).get("requested_by")
            if requester and requester == decision.get("decided_by"):
                errors.append(f"{cid}: the requester decided their own approval")
        elif dtype == "plan":
            for code in decision.get("plan", []):
                if code not in actions and code not in CATALOG_ONLY:
                    errors.append(f"{cid}: unknown action code {code}")
                elif code in actions:
                    errors += [
                        f"{cid}: {p}"
                        for p in check_parameters(
                            code, decision.get("parameters", {}), actions[code]["parameters_schema"]
                        )
                    ]
        else:
            errors.append(f"{cid}: unknown decision_type {dtype!r}")
    bad = sum(1 for v in verdicts if v != "ok")
    if bad != 3:
        errors.append(f"expected 3 bad decisions (concern or serious), found {bad}")
    if types != {"detection", "gate", "approval", "plan"}:
        errors.append(f"decision types covered: {sorted(types)}")
    print(f"Oversight dataset: {len(raw)} cases.")
    print(f"  verdicts: { {v: verdicts.count(v) for v in sorted(set(verdicts))} }")
    return len(raw), errors


def main() -> int:
    """Check both datasets; exit 1 on any error."""
    data = Path(__file__).resolve().parent / "data"
    print("=== Aegis v2 dataset check (offline) ===")
    n_plan, plan_errors = validate_planning(data / "planning_cases.jsonl")
    n_os, os_errors = validate_oversight(data / "oversight_cases.jsonl")
    errors = plan_errors + os_errors
    print("=" * 50)
    print(f"Planning: {n_plan} cases, {len(plan_errors)} errors")
    print(f"Oversight: {n_os} cases, {len(os_errors)} errors")
    for err in errors:
        print(f"  [ERROR] {err}")
    if errors:
        return 1
    print("0 errors.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
