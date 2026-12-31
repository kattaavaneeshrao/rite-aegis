"""Product packs: an application's rules and actions as one file an Admin imports (story A-03).

Nothing loads by itself. An Admin imports a pack file into an application from the console's
Catalog (POST /products/{product}/pack:import, or `python -m app.cli import-pack`); from then on
the database holds its rules and actions, and an Admin edits them in the Catalog
(app.services.catalog_edit). Packs are data, not code (TRD P3).

A pack file (format `aegis-pack/1`, JSON) holds the product key and a version, its `faults` (the
knowledge-base fault catalog items with a `detection` block: each is a rule, decision G5), its
`actions` and, optionally, its `log_mapping` and `freshness` schedule (story A-04). RiteSync's is
written from its pack's sources by `python -m app.cli export-pack` (backend/packs/ritesync/ for
the actions, log mapping and schedule, packs/ritesync/knowledge/catalog/faults/ for the faults);
a test fails when the committed file is stale.

An import adds and updates rules and actions by code, sets the log mapping and freshness schedule
when the file has them, and writes one PACK_IMPORTED block when anything changed. It disables and
deletes nothing: rules an Admin added stay, and incidents keep referring to the codes they fired
on. The platform's U01 and U02 come with every application
(decision G9).
"""

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar

import yaml
from jsonschema import Draft202012Validator
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.catalog import Action, Rule
from app.models.product import Product
from app.repositories.audit_repo import AuditRepository
from app.schemas.audit import AuditActor
from app.schemas.rule_detection import RuleDetection
from app.services.platform_rules import platform_rule_rows

PACKS_DIR = Path(__file__).resolve().parents[2] / "packs"
# The knowledge packs: the repository's packs/ locally, /packs in the backend image.
KNOWLEDGE_PACKS_DIR = Path(__file__).resolve().parents[3] / "packs"
PACK_SCHEMA_PATH = PACKS_DIR / "schemas" / "pack.schema.json"
PACK_FILES = ("pack.yaml", "actions.yaml")
PACK_FILE_FORMAT = "aegis-pack/1"
# A fault's catalog severity is its rule's default priority.
SEVERITY_PRIORITY = {"critical": "CRITICAL", "high": "HIGH", "medium": "MEDIUM", "low": "LOW"}


def catalog_faults_dir(pack_directory: Path) -> Path:
    """Where a pack's rules are: its product's fault catalog in the knowledge packs."""
    return KNOWLEDGE_PACKS_DIR / pack_directory.name / "knowledge" / "catalog" / "faults"


def pack_file_path(pack_directory: Path) -> Path:
    """The pack's importable file, beside its sources: e.g. ritesync/RITESYNC.aegis-pack.json."""
    return pack_directory / f"{pack_directory.name.upper()}.aegis-pack.json"


CatalogItem = TypeVar("CatalogItem", Rule, Action)

# What a rule's action_parameters may refer to, filled from the incident when an action runs.
PLACEHOLDERS = ("entity", "product", "environment", "rule")
PLACEHOLDER = re.compile(r"\{([a-z_]+)\}")


# An action's preview: "{name}" is a parameter; "{name|text}" shows text when it isn't given.
PREVIEW_PLACEHOLDER = re.compile(r"\{([a-z_]+)(?:\|([^}]*))?\}")


def render_preview(template: str, parameters: dict[str, Any]) -> str:
    """The action's call in words, e.g. "Re-queue STG_X with its configured load type"."""

    def value(match: re.Match[str]) -> str:
        given = parameters.get(match.group(1))
        if given not in (None, ""):
            return str(given)
        return match.group(2) if match.group(2) is not None else match.group(0)

    return PREVIEW_PLACEHOLDER.sub(value, template)


def match_groups(detection: dict[str, Any] | None) -> set[str]:
    """The named groups of a rule's message_regex: values a plan may take from the line."""
    regex = ((detection or {}).get("match") or {}).get("message_regex")
    return set(re.compile(regex).groupindex) - {"entity_id"} if regex else set()


def fill_action_parameters(
    templates: dict[str, str] | None, values: dict[str, str]
) -> dict[str, str]:
    """Fill a rule's action_parameters, e.g. {"table": "{entity}"} -> {"table": "STG_X"}."""
    return {
        name: PLACEHOLDER.sub(lambda match: values[match.group(1)], template)
        for name, template in (templates or {}).items()
    }


def single_action(
    steps: list[dict[str, Any]],
) -> tuple[str | None, dict[str, str] | None]:
    """The rule's single `action` and its parameters: set only for a one-step plan filled from
    the incident alone. Longer plans, and steps that need values from the matched line, are kept
    as `action_plan` for the plan proposals of story 21."""
    if len(steps) != 1:
        return None, None
    needs = set(PLACEHOLDER.findall(" ".join(steps[0]["parameters"].values())))
    if not needs <= set(PLACEHOLDERS):
        return None, None
    return steps[0]["code"], (steps[0]["parameters"] or None)


RULE_FIELDS = (
    "name",
    "component",
    "signature",
    "default_tier",
    "default_priority",
    "grouping_window_seconds",
    "action_code",
    "action_parameters",
    "action_plan",
    "enabled",
    "detection",
    "pack_version",
)
ACTION_FIELDS = (
    "name",
    "description",
    "preview",
    "endpoint_path",
    "parameters_schema",
    "precondition",
    "verification",
    "rollback",
    "affected_systems",
    "affects",
    "enabled",
    "pack_version",
)


class PackError(Exception):
    """A pack that can't be loaded. The message names the file (or the item) and the field."""


@dataclass(frozen=True)
class Pack:
    product: str
    version: str
    rules: list[dict[str, Any]] = field(default_factory=list)
    actions: list[dict[str, Any]] = field(default_factory=list)
    # How its log lines map onto signals (signals.yaml, without its product key), and the tables
    # it loads on a schedule (freshness.yaml); None when the pack doesn't set them.
    log_mapping: dict[str, Any] | None = None
    freshness: dict[str, Any] | None = None
    # Its fault documents as written, for the knowledge base (story A-05).
    faults: list[dict[str, Any]] = field(default_factory=list)


def discover_packs(root: Path = PACKS_DIR) -> list[Path]:
    """The pack sources in the repository, for writing their files."""
    return sorted(path.parent for path in root.glob("*/pack.yaml"))


def fault_rules(faults: list[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
    """The rules some fault catalog items define, each labelled for errors (G5).

    A fault becomes a rule when it has a `detection` block; its default priority comes from its
    severity, and its fix from its `action` or `action_plan` (an ordered plan under one
    approval, G22)."""
    rules: list[dict[str, Any]] = []
    for label, item in faults:
        try:
            detection = RuleDetection.model_validate(item["detection"])
        except ValidationError as exc:
            first = exc.errors()[0]
            where = ".".join(str(part) for part in first["loc"])
            raise PackError(f"{label}: detection.{where}: {first['msg']}") from exc
        severity = item.get("severity")
        if severity not in SEVERITY_PRIORITY:
            raise PackError(
                f"{label}: severity {severity!r} gives the rule no priority; use one of "
                f"{', '.join(SEVERITY_PRIORITY)}"
            )
        plan = item.get("action_plan") or ([item["action"]] if item.get("action") else [])
        steps = [
            {"code": step.get("code"), "parameters": dict(step.get("parameters") or {})}
            for step in plan
        ]
        action, parameters = single_action(steps)
        rules.append(
            {
                "code": item.get("item_id"),
                "name": item.get("title"),
                "component": item.get("component") or "Unknown",
                "signature": item.get("description") or item.get("title"),
                "default_tier": item.get("tier"),
                "default_priority": SEVERITY_PRIORITY[severity],
                "grouping_window_seconds": detection.grouping_window_seconds,
                "action": action,
                "action_parameters": parameters,
                "action_plan": steps or None,
                "enabled": detection.enabled,
                "detection": detection.model_dump(mode="json", exclude_none=True),
            }
        )
    return rules


def _catalog_faults(faults_dir: Path) -> list[tuple[str, dict[str, Any]]]:
    if not faults_dir.is_dir():
        raise PackError(f"{faults_dir}: missing; a pack's rules come from its fault catalog")
    found: list[tuple[str, dict[str, Any]]] = []
    for path in sorted(faults_dir.glob("*.json")):
        try:
            item = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise PackError(f"{path}: not valid JSON: {exc}") from exc
        if isinstance(item, dict) and "detection" in item:
            found.append((str(path), item))
    return found


def read_catalog_rules(faults_dir: Path) -> tuple[list[dict[str, Any]], list[Path]]:
    """The rules a product's fault catalog defines, and the file each came from (G5)."""
    faults = _catalog_faults(faults_dir)
    return fault_rules(faults), [Path(label) for label, _ in faults]


def _pack_documents(directory: Path) -> dict[str, dict[str, Any]]:
    if (directory / "rules.yaml").exists():
        raise PackError(
            f"{directory / 'rules.yaml'}: rules now come from the knowledge-base fault catalog "
            "(decision G5); move the rule there and delete this file"
        )
    documents: dict[str, dict[str, Any]] = {}
    for name in PACK_FILES:
        path = directory / name
        if not path.is_file():
            raise PackError(f"{path}: missing")
        try:
            loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as exc:
            raise PackError(f"{path}: not valid YAML: {exc}") from exc
        if not isinstance(loaded, dict):
            raise PackError(f"{path}: must be a mapping")
        documents[name] = loaded
    return documents


def _optional_yaml(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise PackError(f"{path}: not valid YAML: {exc}") from exc
    if not isinstance(loaded, dict):
        raise PackError(f"{path}: must be a mapping")
    return {key: value for key, value in loaded.items() if key != "product"}


def _log_settings(directory: Path) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    return _optional_yaml(directory / "signals.yaml"), _optional_yaml(directory / "freshness.yaml")


def read_pack(directory: Path, faults_dir: Path | None = None) -> Pack:
    """Read and validate a pack from its sources: its files in `directory`, its rules from its
    fault catalog."""
    documents = _pack_documents(directory)
    faults = _catalog_faults(faults_dir or catalog_faults_dir(directory))
    log_mapping, freshness = _log_settings(directory)
    return _validated(
        {**documents["pack.yaml"]},
        faults,
        documents["actions.yaml"].get("actions", []),
        pack_label=str(directory / "pack.yaml"),
        actions_label=str(directory / "actions.yaml"),
        log_mapping=log_mapping,
        freshness=freshness,
        settings_labels=(str(directory / "signals.yaml"), str(directory / "freshness.yaml")),
    )


def pack_file_from_sources(directory: Path, faults_dir: Path | None = None) -> dict[str, Any]:
    """The importable file for a pack's sources (checked first, so it imports)."""
    read_pack(directory, faults_dir)
    documents = _pack_documents(directory)
    faults = _catalog_faults(faults_dir or catalog_faults_dir(directory))
    log_mapping, freshness = _log_settings(directory)
    document: dict[str, Any] = {
        "format": PACK_FILE_FORMAT,
        "product": documents["pack.yaml"]["product"],
        "version": documents["pack.yaml"]["version"],
        "faults": [item for _, item in faults],
        "actions": documents["actions.yaml"].get("actions", []),
    }
    if log_mapping is not None:
        document["log_mapping"] = log_mapping
    if freshness is not None:
        document["freshness"] = freshness
    return document


def write_pack_file(document: dict[str, Any], path: Path) -> None:
    path.write_text(
        json.dumps(document, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n"
    )


def read_pack_file(document: Any) -> Pack:
    """Read and validate an imported pack file."""
    if not isinstance(document, dict):
        raise PackError("A pack file is a JSON object")
    if document.get("format") != PACK_FILE_FORMAT:
        raise PackError(f"format: this isn't an {PACK_FILE_FORMAT} file")
    faults = document.get("faults")
    actions = document.get("actions")
    if not isinstance(faults, list) or not isinstance(actions, list):
        raise PackError("faults and actions: each must be a list")
    labelled: list[tuple[str, dict[str, Any]]] = []
    for n, item in enumerate(faults):
        if not isinstance(item, dict) or "detection" not in item:
            raise PackError(f"faults[{n}]: a fault with a detection block")
        labelled.append((f"faults[{n}] ({item.get('item_id', '?')})", item))
    log_mapping, freshness = document.get("log_mapping"), document.get("freshness")
    for name, value in (("log_mapping", log_mapping), ("freshness", freshness)):
        if value is not None and not isinstance(value, dict):
            raise PackError(f"{name}: must be an object")
    return _validated(
        {"product": document.get("product"), "version": document.get("version")},
        labelled,
        actions,
        pack_label="the file",
        actions_label="actions",
        log_mapping=log_mapping,
        freshness=freshness,
        settings_labels=("log_mapping", "freshness"),
    )


def _validated(
    header: dict[str, Any],
    faults: list[tuple[str, dict[str, Any]]],
    actions: list[Any],
    *,
    pack_label: str,
    actions_label: str,
    log_mapping: dict[str, Any] | None = None,
    freshness: dict[str, Any] | None = None,
    settings_labels: tuple[str, str] = ("log_mapping", "freshness"),
) -> Pack:
    rules = fault_rules(faults)
    sources = [label for label, _ in faults]
    combined: dict[str, Any] = {**header, "rules": rules, "actions": actions}
    schema = json.loads(PACK_SCHEMA_PATH.read_text(encoding="utf-8"))
    errors = sorted(
        Draft202012Validator(schema).iter_errors(combined), key=lambda e: list(e.absolute_path)
    )
    if errors:
        raise PackError(
            "; ".join(
                _describe(pack_label, actions_label, sources, error.absolute_path, error.message)
                for error in errors
            )
        )
    _check_references(actions_label, sources, combined)
    # Imported here: the log settings read the signal mapping, which reads PACKS_DIR from here.
    from app.services.log_settings import LogSettingsError, freshness_from, mapping_from

    try:
        if log_mapping is not None:
            mapping_from(combined["product"], log_mapping)
    except LogSettingsError as exc:
        raise PackError(f"{settings_labels[0]}: {exc}") from exc
    try:
        if freshness is not None:
            freshness_from(freshness)
    except LogSettingsError as exc:
        raise PackError(f"{settings_labels[1]}: {exc}") from exc
    return Pack(
        product=combined["product"],
        version=combined["version"],
        rules=combined["rules"],
        actions=combined["actions"],
        log_mapping=log_mapping,
        freshness=freshness,
        faults=[item for _, item in faults],
    )


def _describe(
    pack_label: str, actions_label: str, sources: list[str], path: Any, message: str
) -> str:
    parts = list(path)
    if parts and parts[0] == "rules" and len(parts) > 1 and isinstance(parts[1], int):
        # The rule's own catalog item, and the rule field (catalog names differ: see above).
        return f"{sources[parts[1]]}: {'.'.join(str(p) for p in parts[2:]) or '(rule)'}: {message}"
    label = actions_label if parts and parts[0] == "actions" else pack_label
    location = ".".join(str(part) for part in parts) or "(top level)"
    return f"{label}: {location}: {message}"


def check_action_fields(action: dict[str, Any], label: str) -> None:
    """One action against the pack schema's own rules for actions (its code, endpoint path,
    affects...), then what the schema can't say."""
    schema = json.loads(PACK_SCHEMA_PATH.read_text(encoding="utf-8"))["properties"]["actions"]
    errors = sorted(
        Draft202012Validator(schema["items"]).iter_errors(action),
        key=lambda e: list(e.absolute_path),
    )
    if errors:
        where = ".".join(str(part) for part in errors[0].absolute_path) or "(action)"
        raise PackError(f"{label}: {where}: {errors[0].message}")
    if not action["endpoint_path"].endswith(f"/{action['code']}"):
        raise PackError(f"{label}: endpoint_path: must end with its code, {action['code']}")
    check_action(action, label)


def check_action(action: dict[str, Any], label: str) -> None:
    """What the schema can't say about an action: its preview and parameters_schema."""
    names = set(action["parameters_schema"].get("properties") or {})
    unknown = {m.group(1) for m in PREVIEW_PLACEHOLDER.finditer(action["preview"])} - names
    if unknown:
        raise PackError(
            f"{label}: action {action['code']} preview names {sorted(unknown)}, which aren't "
            "among its parameters"
        )
    try:
        Draft202012Validator.check_schema(action["parameters_schema"])
    except Exception as exc:
        raise PackError(
            f"{label}: action {action['code']} has an invalid parameters_schema: {exc}"
        ) from exc


def check_plan(
    rule: dict[str, Any], label: str, action_codes: set[str], actions_label: str
) -> None:
    """A rule's fix only uses actions that exist, with placeholders it can fill."""
    if rule.get("action_parameters") and rule["action"] is None:
        raise PackError(f"{label}: rule {rule['code']} has action parameters but maps to no action")
    for name, template in (rule.get("action_parameters") or {}).items():
        unknown = set(PLACEHOLDER.findall(template)) - set(PLACEHOLDERS)
        if unknown:
            raise PackError(
                f"{label}: rule {rule['code']} parameter {name} uses unknown placeholders "
                f"{sorted(unknown)}; allowed: {list(PLACEHOLDERS)}"
            )
    if rule["action"] is not None and rule["action"] not in action_codes:
        raise PackError(
            f"{label}: rule {rule['code']} maps to action {rule['action']}, which "
            f"{actions_label} doesn't define"
        )
    allowed = set(PLACEHOLDERS) | match_groups(rule.get("detection"))
    for n, step in enumerate(rule.get("action_plan") or [], start=1):
        if step["code"] not in action_codes:
            raise PackError(
                f"{label}: rule {rule['code']} plan step {n} is action {step['code']}, which "
                f"{actions_label} doesn't define"
            )
        for name, template in step["parameters"].items():
            unknown = set(PLACEHOLDER.findall(template)) - allowed
            if unknown:
                raise PackError(
                    f"{label}: rule {rule['code']} parameter {name} uses unknown placeholders "
                    f"{sorted(unknown)} (plan step {n}); allowed: {sorted(allowed)}"
                )


def _check_references(actions_label: str, sources: list[str], pack: dict[str, Any]) -> None:
    codes = [rule["code"] for rule in pack["rules"]]
    duplicates = sorted({code for code in codes if codes.count(code) > 1})
    if duplicates:
        raise PackError(f"{sources[0]}: duplicate rule codes {duplicates}")
    action_codes_listed = [item["code"] for item in pack["actions"]]
    duplicates = sorted({c for c in action_codes_listed if action_codes_listed.count(c) > 1})
    if duplicates:
        raise PackError(f"{actions_label}: duplicate codes {duplicates}")
    for rule, source in zip(pack["rules"], sources, strict=True):
        check_plan(rule, source, set(action_codes_listed), actions_label)
    for action in pack["actions"]:
        check_action(action, actions_label)


def rule_row(rule: dict[str, Any], version: str) -> dict[str, Any]:
    return {
        "code": rule["code"],
        "name": rule["name"],
        "component": rule["component"],
        "signature": rule["signature"],
        "default_tier": rule["default_tier"],
        "default_priority": rule["default_priority"],
        "grouping_window_seconds": rule["grouping_window_seconds"],
        "action_code": rule["action"],
        "action_parameters": rule.get("action_parameters"),
        "action_plan": rule.get("action_plan"),
        "enabled": rule["enabled"],
        "detection": rule.get("detection"),
        "pack_version": version,
    }


def action_row(action: dict[str, Any], version: str) -> dict[str, Any]:
    return {
        **{name: action[name] for name in ACTION_FIELDS if name != "pack_version"},
        "code": action["code"],
        "pack_version": version,
    }


async def import_pack(
    session: AsyncSession,
    product: str,
    pack: Pack,
    *,
    actor: AuditActor,
    reason: str,
) -> list[str]:
    """Bring `pack`'s rules and actions into the application `product`'s catalogs. Returns what
    changed; the caller commits (or rolls back, to only see what an import would do).

    The pack goes into the application the Admin chose, whichever one it was written for (its
    `product`, e.g. RITESYNC's pack into an application registered as RISY); the audit block
    says both."""
    target = product.upper()
    found = (
        await session.execute(select(Product).where(Product.key == target))
    ).scalar_one_or_none()
    if found is None:
        raise PackError(f"{target} is not in the product registry; register it first")
    rules = [rule_row(rule, pack.version) for rule in pack.rules] + platform_rule_rows()
    actions = [action_row(action, pack.version) for action in pack.actions]
    # Actions first, so the rules' plans refer to actions that are there.
    changes = await _upsert(session, Action, found.id, actions, ACTION_FIELDS, "action")
    changes += await _upsert(session, Rule, found.id, rules, RULE_FIELDS, "rule")
    from app.services.log_settings import save_freshness, save_mapping

    if pack.log_mapping is not None:
        _, changed = await save_mapping(
            session, target, pack.log_mapping, actor=actor, reason=reason
        )
        if changed:
            changes.append("log mapping set")
    if pack.freshness is not None:
        _, changed = await save_freshness(
            session, target, pack.freshness, actor=actor, reason=reason
        )
        if changed:
            changes.append("freshness schedule set")
    if changes:
        await AuditRepository(session).append_block(
            "PACK_IMPORTED",
            {
                "product": target,
                "written_for": pack.product,
                "version": pack.version,
                "changes": changes,
            },
            actor=actor,
            target_type="pack",
            target_id=target,
            reason=reason,
        )
    await session.flush()
    return changes


async def ensure_platform_rules(session: AsyncSession, product_id: Any) -> list[str]:
    """U01 and U02 for an application (G9): the rule-free checks raise them, so every
    application has them from its registration."""
    return await _upsert(session, Rule, product_id, platform_rule_rows(), RULE_FIELDS, "rule")


async def _upsert(
    session: AsyncSession,
    model: type[CatalogItem],
    product_id: Any,
    rows: list[dict[str, Any]],
    fields: tuple[str, ...],
    label: str,
) -> list[str]:
    existing = {
        item.code: item
        for item in (
            await session.execute(select(model).where(model.product_id == product_id))
        ).scalars()
    }
    changes: list[str] = []
    for row in rows:
        current = existing.get(row["code"])
        if current is None:
            session.add(model(product_id=product_id, **row))
            changes.append(f"{label} {row['code']} added")
            continue
        changed = [name for name in fields if getattr(current, name) != row[name]]
        for name in changed:
            setattr(current, name, row[name])
        if changed:
            changes.append(f"{label} {row['code']} updated: {', '.join(changed)}")
    await session.flush()
    return changes
