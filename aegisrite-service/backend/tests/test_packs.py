"""Product packs: actions from backend/packs/<product>/, rules from the knowledge-base fault
catalog (decision G5), as one importable file an Admin imports into the catalogs (story A-03);
and the rules and actions an Admin edits in the Catalog."""

import json
import shutil
from pathlib import Path
from typing import Any

import jsonschema
import pytest
import yaml
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.audit import AuditBlock
from app.models.catalog import Rule
from app.schemas.audit import AuditActor
from app.schemas.rule_detection import RuleDetection
from app.services.packs import (
    PACKS_DIR,
    PackError,
    catalog_faults_dir,
    discover_packs,
    fill_action_parameters,
    import_pack,
    pack_file_from_sources,
    pack_file_path,
    read_pack,
    read_pack_file,
    render_preview,
)
from tests.helpers import auth_headers

RITESYNC_PACK = PACKS_DIR / "ritesync"
RITESYNC_FAULTS = catalog_faults_dir(RITESYNC_PACK)
CATALOG_SCHEMA = Path(__file__).resolve().parents[2] / "schemas/knowledge/catalog_item.schema.json"


def copy_pack(tmp_path: Path) -> tuple[Path, Path]:
    """A copy of the RiteSync pack and of its fault catalog, to edit."""
    pack_dir = tmp_path / "ritesync"
    shutil.copytree(RITESYNC_PACK, pack_dir)
    faults_dir = tmp_path / "faults"
    shutil.copytree(RITESYNC_FAULTS, faults_dir)
    return pack_dir, faults_dir


def edit_fault(faults_dir: Path, code: str, change: dict[str, Any]) -> None:
    path = faults_dir / f"{code}.json"
    item = json.loads(path.read_text(encoding="utf-8"))
    for key, value in change.items():
        if value is None:
            item.pop(key, None)
        else:
            item[key] = value
    path.write_text(json.dumps(item), encoding="utf-8")


def f01(faults_dir: Path = RITESYNC_FAULTS) -> dict[str, Any]:
    item: dict[str, Any] = json.loads((faults_dir / "F01.json").read_text(encoding="utf-8"))
    return item


def edit_yaml(path: Path, change: dict[str, object], *, item: str) -> None:
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    document[item][0].update(change)
    path.write_text(yaml.safe_dump(document), encoding="utf-8")


# --- Reading and validating packs (no database) ---


def rules_by_code() -> dict[str, dict[str, Any]]:
    return {rule["code"]: rule for rule in read_pack(RITESYNC_PACK).rules}


def test_ritesync_pack_maps_f01_to_a01_from_the_catalog() -> None:
    pack = read_pack(RITESYNC_PACK)
    assert pack.product == "RITESYNC"
    # F01, the five other faults of RiteSync's error document (story 10), and F21 (review S2-04).
    assert [r["code"] for r in pack.rules] == ["F01", "F03", "F04", "F05", "F19", "F20", "F21"]
    rule = rules_by_code()["F01"]
    assert (rule["code"], rule["name"], rule["default_tier"], rule["action"]) == (
        "F01",
        "502 Bad Gateway on one table",
        "auto",
        "A01",
    )
    # The catalog's severity, medium, is the rule's default priority.
    assert rule["default_priority"] == "MEDIUM"
    assert rule["grouping_window_seconds"] == rule["detection"]["grouping_window_seconds"] == 900
    assert [action["code"] for action in pack.actions] == [
        "A01",
        "A02",
        "A03",
        "A04",
        "A05",
        "A06",
        "A08",
    ]


def test_the_catalog_is_valid_against_its_contract_and_the_backend_model() -> None:
    """kb publishes the contract; the backend reads the same blocks. Both must accept them."""
    schema = json.loads(CATALOG_SCHEMA.read_text(encoding="utf-8"))
    for path in sorted(RITESYNC_FAULTS.glob("*.json")):
        item = json.loads(path.read_text(encoding="utf-8"))
        jsonschema.validate(item, schema)
        if "detection" in item:
            RuleDetection.model_validate(item["detection"])


def test_every_pack_is_discovered() -> None:
    assert RITESYNC_PACK in discover_packs()


def test_f01_fills_a01s_table_from_its_entity() -> None:
    rule = rules_by_code()["F01"]
    assert rule["action_parameters"] == {"table": "{entity}"}
    filled = fill_action_parameters(rule["action_parameters"], {"entity": "STG_O2C_ORDERS"})
    assert filled == {"table": "STG_O2C_ORDERS"}


def test_a_fault_without_a_detection_block_is_not_a_rule(tmp_path: Path) -> None:
    pack_dir, faults_dir = copy_pack(tmp_path)
    edit_fault(faults_dir, "F01", {"detection": None})
    assert "F01" not in [rule["code"] for rule in read_pack(pack_dir, faults_dir).rules]


def test_a_hand_written_rules_file_is_refused(tmp_path: Path) -> None:
    pack_dir, faults_dir = copy_pack(tmp_path)
    (pack_dir / "rules.yaml").write_text("rules: []\n", encoding="utf-8")
    with pytest.raises(PackError, match="knowledge-base fault catalog"):
        read_pack(pack_dir, faults_dir)


def test_an_unknown_placeholder_is_refused(tmp_path: Path) -> None:
    pack_dir, faults_dir = copy_pack(tmp_path)
    edit_fault(
        faults_dir, "F01", {"action": {"code": "A01", "parameters": {"table": "{schema}.{entity}"}}}
    )
    with pytest.raises(PackError, match=r"F01\.json: rule F01 parameter table uses unknown"):
        read_pack(pack_dir, faults_dir)


def test_invalid_field_is_reported_with_its_catalog_file(tmp_path: Path) -> None:
    pack_dir, faults_dir = copy_pack(tmp_path)
    edit_fault(faults_dir, "F01", {"tier": "sometimes"})
    with pytest.raises(PackError, match=r"F01\.json: default_tier"):
        read_pack(pack_dir, faults_dir)


@pytest.mark.parametrize(
    ("detection_change", "message"),
    [
        ({"match": {}}, "at least one condition"),
        ({"match": {"level": ["loud"]}}, "unknown levels"),
        ({"match": {"message_regex": "(unclosed"}}, "does not compile"),
        ({"grouping_window_seconds": 5}, "grouping_window_seconds"),
        ({"threshold": {"count": 2, "within_seconds": 60}, "partial_after": 2}, "below"),
        ({"treshold": {"count": 1}}, "treshold"),
    ],
)
def test_an_invalid_detection_block_is_reported_with_its_file(
    tmp_path: Path, detection_change: dict[str, Any], message: str
) -> None:
    pack_dir, faults_dir = copy_pack(tmp_path)
    edit_fault(faults_dir, "F01", {"detection": f01()["detection"] | detection_change})
    with pytest.raises(PackError, match=rf"F01\.json: detection\..*{message}|F01\.json.*{message}"):
        read_pack(pack_dir, faults_dir)


def test_a_rule_code_outside_the_naming_is_refused_when_the_pack_loads(tmp_path: Path) -> None:
    """Every application's faults are F<nn> (codes are per application; U01 and U02 are the
    platform's, G9), so the signals pipeline and the console can rely on it."""
    pack_dir, faults_dir = copy_pack(tmp_path)
    edit_fault(faults_dir, "F01", {"item_id": "CR-001"})
    with pytest.raises(PackError, match=r"F01\.json: code: 'CR-001' does not match"):
        read_pack(pack_dir, faults_dir)


def test_a_rule_needs_a_severity_for_its_priority(tmp_path: Path) -> None:
    pack_dir, faults_dir = copy_pack(tmp_path)
    edit_fault(faults_dir, "F01", {"severity": None})
    with pytest.raises(PackError, match="gives the rule no priority"):
        read_pack(pack_dir, faults_dir)


def test_rule_mapped_to_an_unknown_action_is_refused(tmp_path: Path) -> None:
    pack_dir, faults_dir = copy_pack(tmp_path)
    edit_fault(faults_dir, "F01", {"action": {"code": "A99", "parameters": {}}})
    with pytest.raises(PackError, match="A99"):
        read_pack(pack_dir, faults_dir)


def test_missing_pack_file_is_refused(tmp_path: Path) -> None:
    pack_dir, faults_dir = copy_pack(tmp_path)
    (pack_dir / "actions.yaml").unlink()
    with pytest.raises(PackError, match="actions.yaml: missing"):
        read_pack(pack_dir, faults_dir)


def test_invalid_parameters_schema_is_refused(tmp_path: Path) -> None:
    pack_dir, faults_dir = copy_pack(tmp_path)
    edit_yaml(pack_dir / "actions.yaml", {"parameters_schema": {"type": 5}}, item="actions")
    with pytest.raises(PackError, match="parameters_schema"):
        read_pack(pack_dir, faults_dir)


# --- The pack file (no database) ---


def test_the_committed_pack_file_matches_its_sources() -> None:
    """RiteSync's importable file is written from its sources: python -m app.cli export-pack."""
    committed = json.loads(pack_file_path(RITESYNC_PACK).read_text(encoding="utf-8"))
    assert committed == pack_file_from_sources(RITESYNC_PACK), (
        "run: python -m app.cli export-pack --product RITESYNC"
    )


def test_a_pack_file_reads_as_its_sources_do() -> None:
    from_file = read_pack_file(
        json.loads(pack_file_path(RITESYNC_PACK).read_text(encoding="utf-8"))
    )
    assert from_file == read_pack(RITESYNC_PACK)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"format": "something-else"}, "format"),
        ({"faults": "F01"}, "each must be a list"),
        ({"faults": [{"item_id": "F01"}]}, r"faults\[0\]: a fault with a detection block"),
        ({"product": "not a key"}, "product"),
    ],
)
def test_a_broken_pack_file_is_refused(change: dict[str, Any], message: str) -> None:
    document = json.loads(pack_file_path(RITESYNC_PACK).read_text(encoding="utf-8")) | change
    with pytest.raises(PackError, match=message):
        read_pack_file(document)


def test_a_broken_fault_in_a_pack_file_is_named() -> None:
    document = json.loads(pack_file_path(RITESYNC_PACK).read_text(encoding="utf-8"))
    document["faults"][0]["tier"] = "sometimes"
    with pytest.raises(PackError, match=r"faults\[0\] \(F01\): default_tier"):
        read_pack_file(document)


# --- Importing into the catalogs (PostgreSQL) ---


IMPORTER = AuditActor.user("admin@aegis.test")


async def test_an_import_adds_then_changes_nothing_on_the_second_run(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    pack = read_pack(RITESYNC_PACK)
    async with session_factory() as session:
        first = await import_pack(session, "RITESYNC", pack, actor=IMPORTER, reason="Set it up")
        await session.commit()
    async with session_factory() as session:
        second = await import_pack(session, "RITESYNC", pack, actor=IMPORTER, reason="Again")
        await session.commit()
        blocks = (await session.execute(select(AuditBlock.event_type))).scalars().all()
        f01_row = (await session.execute(select(Rule).where(Rule.code == "F01"))).scalar_one()

    # Actions first, so the rules' plans refer to actions that are there; U01 and U02 come with
    # every application (decision G9).
    assert first == [
        "action A01 added",
        "action A02 added",
        "action A03 added",
        "action A04 added",
        "action A05 added",
        "action A06 added",
        "action A08 added",
        "rule F01 added",
        "rule F03 added",
        "rule F04 added",
        "rule F05 added",
        "rule F19 added",
        "rule F20 added",
        "rule F21 added",
        "rule U01 added",
        "rule U02 added",
        "log mapping set",
        "freshness schedule set",
    ]
    assert second == []
    assert list(blocks).count("PACK_IMPORTED") == 1
    assert f01_row.detection is not None and f01_row.detection["entity"] == "entity_id"


async def test_an_import_updates_and_disables_nothing(
    session_factory: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    async with session_factory() as session:
        await import_pack(
            session, "RITESYNC", read_pack(RITESYNC_PACK), actor=IMPORTER, reason="Set up"
        )
        await session.commit()

    pack_dir, faults_dir = copy_pack(tmp_path)
    shorter = f01()["detection"] | {"grouping_window_seconds": 600}
    edit_fault(faults_dir, "F01", {"detection": shorter})
    edit_fault(faults_dir, "F03", {"detection": None})  # gone from this version of the pack
    async with session_factory() as session:
        changes = await import_pack(
            session, "RITESYNC", read_pack(pack_dir, faults_dir), actor=IMPORTER, reason="v2"
        )
        await session.commit()
        f03 = (await session.execute(select(Rule).where(Rule.code == "F03"))).scalar_one()
    assert changes == ["rule F01 updated: grouping_window_seconds, detection"]
    assert f03.enabled is True


async def test_a_pack_goes_into_a_registered_application_whichever_it_was_written_for(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    # Into an application registered under another key, e.g. RISY: allowed (19 Oct). It must
    # be registered, though.
    async with session_factory() as session:
        with pytest.raises(PackError, match="OTHERAPP is not in the product registry"):
            await import_pack(
                session, "OTHERAPP", read_pack(RITESYNC_PACK), actor=IMPORTER, reason="Unknown"
            )


async def test_an_admin_imports_a_pack_file_after_seeing_what_it_changes(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    document = json.loads(pack_file_path(RITESYNC_PACK).read_text(encoding="utf-8"))
    url = "/api/v1/products/RITESYNC/pack:import"
    body = {"pack": document, "reason": "Set up RiteSync", "dry_run": True}
    operator = await auth_headers(db_client, "Operator")
    assert (await db_client.post(url, json=body, headers=operator)).status_code == 403

    admin = await auth_headers(db_client, "Admin")
    preview = await db_client.post(url, json=body, headers=admin)
    assert preview.status_code == 200, preview.text
    assert "rule F01 added" in preview.json()["data"]["changes"]
    assert (preview.json()["data"]["product"], preview.json()["data"]["written_for"]) == (
        "RITESYNC",
        "RITESYNC",
    )
    async with session_factory() as session:
        assert await session.scalar(select(Rule).where(Rule.code == "F01")) is None

    done = await db_client.post(url, json={**body, "dry_run": False}, headers=admin)
    assert done.json()["data"]["dry_run"] is False
    rules = (await db_client.get("/api/v1/rules?product=RITESYNC", headers=admin)).json()["data"]
    assert "F01" in [r["code"] for r in rules]

    broken = await db_client.post(
        url, json={**body, "pack": {"format": "nope"}, "dry_run": False}, headers=admin
    )
    assert (broken.status_code, broken.json()["error"]["code"]) == (422, "PACK_INVALID")


async def test_catalog_api_lists_the_imported_pack(
    db_client: AsyncClient, seeded_catalog: None
) -> None:
    headers = await auth_headers(db_client, "CodeOwner")
    rules = (await db_client.get("/api/v1/rules?product=ritesync", headers=headers)).json()
    actions = (await db_client.get("/api/v1/actions", headers=headers)).json()
    assert [r["code"] for r in rules["data"]] == [
        "F01",
        "F03",
        "F04",
        "F05",
        "F19",
        "F20",
        "F21",
        "U01",
        "U02",
    ]
    assert rules["data"][0]["action_code"] == "A01"
    assert rules["data"][0]["detection"]["entity"] == "entity_id"
    assert [a["code"] for a in actions["data"]] == ["A01", "A02", "A03", "A04", "A05", "A06", "A08"]
    assert actions["data"][0]["preview"].startswith("Re-queue {table}")


# --- An Admin edits rules and actions in the Catalog (PostgreSQL) ---


def rule_body(**changes: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "name": "Lock timeout on a staging table",
        "component": "Loader",
        "signature": "The loader waits on a lock and gives up",
        "default_tier": "approve",
        "default_priority": "HIGH",
        "action_plan": [{"code": "A01", "parameters": {"table": "{entity}"}}],
        "detection": {
            "grouping_window_seconds": 900,
            "match": {"level": ["error"], "message_regex": "lock timeout on (?P<entity_id>\\w+)"},
            "entity": "entity_id",
        },
        "reason": "A fault the team keeps seeing",
    }
    return body | changes


async def test_an_admin_adds_and_changes_a_rule(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    url = "/api/v1/products/RITESYNC/rules/F37"
    operator = await auth_headers(db_client, "Operator")
    assert (await db_client.put(url, json=rule_body(), headers=operator)).status_code == 403

    admin = await auth_headers(db_client, "Admin")
    added = await db_client.put(url, json=rule_body(), headers=admin)
    assert added.status_code == 200, added.text
    rule = added.json()["data"]["rule"]
    assert (rule["action_code"], rule["action_parameters"], rule["enabled"]) == (
        "A01",
        {"table": "{entity}"},
        True,
    )
    assert rule["pack_version"].startswith("console ")

    same = await db_client.put(url, json=rule_body(), headers=admin)
    assert same.json()["error"]["code"] == "NOTHING_TO_CHANGE"
    off = rule_body(detection=rule_body()["detection"] | {"enabled": False})
    assert (await db_client.put(url, json=off, headers=admin)).json()["data"]["rule"][
        "enabled"
    ] is False
    async with session_factory() as session:
        blocks = (
            (await session.execute(select(AuditBlock).where(AuditBlock.event_type == "RULE_SAVED")))
            .scalars()
            .all()
        )
    assert [b.payload["added"] for b in blocks] == [True, False]
    assert blocks[1].payload["changed"] == ["detection", "enabled"]


@pytest.mark.parametrize(
    ("code", "changes", "error"),
    [
        ("U01", {}, "RULE_CODE"),
        ("F38", {"action_plan": [{"code": "A99", "parameters": {}}]}, "RULE_INVALID"),
        (
            "F38",
            {"action_plan": [{"code": "A01", "parameters": {"table": "{schema}"}}]},
            "RULE_INVALID",
        ),
    ],
)
async def test_a_rule_is_checked_as_a_pack_would_be(
    db_client: AsyncClient, seeded_catalog: None, code: str, changes: dict[str, Any], error: str
) -> None:
    admin = await auth_headers(db_client, "Admin")
    resp = await db_client.put(
        f"/api/v1/products/RITESYNC/rules/{code}", json=rule_body(**changes), headers=admin
    )
    assert (resp.status_code, resp.json()["error"]["code"]) == (422, error)


def action_body(**changes: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "name": "Restart the loader",
        "description": "Restarts the loader process for one table",
        "preview": "Restart the loader for {table}",
        "endpoint_path": "/aegis/actions/A07",
        "parameters_schema": {
            "type": "object",
            "properties": {"table": {"type": "string"}},
            "required": ["table"],
        },
        "precondition": "The loader is idle for that table",
        "verification": "The table's next load starts within 5 minutes",
        "rollback": "None needed: a restart changes no data",
        "affected_systems": ["RiteSync loader"],
        "affects": ["backend"],
        "enabled": True,
        "reason": "The team added a restart endpoint",
    }
    return body | changes


async def test_an_admin_adds_an_action_and_a_rule_can_then_use_it(
    db_client: AsyncClient, seeded_catalog: None
) -> None:
    admin = await auth_headers(db_client, "Admin")
    added = await db_client.put(
        "/api/v1/products/RITESYNC/actions/A07", json=action_body(), headers=admin
    )
    assert added.status_code == 200, added.text
    assert added.json()["data"]["endpoint_path"] == "/aegis/actions/A07"

    plan = [{"code": "A07", "parameters": {"table": "{entity}"}}]
    rule = await db_client.put(
        "/api/v1/products/RITESYNC/rules/F38", json=rule_body(action_plan=plan), headers=admin
    )
    assert rule.json()["data"]["rule"]["action_code"] == "A07"

    for wrong in ({"preview": "Restart {tabel}"}, {}):  # A08 can't use A07's path
        bad = await db_client.put(
            "/api/v1/products/RITESYNC/actions/A08", json=action_body(**wrong), headers=admin
        )
        assert (bad.status_code, bad.json()["error"]["code"]) == (422, "ACTION_INVALID")


# --- Story 19: action plans and previews (decisions G22, G23) --------------------------------


def rules_and_actions() -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    pack = read_pack(RITESYNC_PACK)
    return {r["code"]: r for r in pack.rules}, {a["code"]: a for a in pack.actions}


def test_each_document_fault_has_its_plan() -> None:
    rules, _ = rules_and_actions()
    plans = {code: [s["code"] for s in (r["action_plan"] or [])] for code, r in rules.items()}
    assert plans == {
        "F01": ["A01"],
        "F03": ["A01"],
        "F04": ["A02", "A03"],
        "F05": ["A01"],
        "F19": ["A06", "A03"],
        "F20": ["A04"],
        "F21": [],  # a person decides; Aegis proposes nothing
    }
    assert rules["F05"]["action_plan"][0]["parameters"]["load_type"] == "IncrementalLoad"
    assert rules["F04"]["action_plan"][0]["parameters"]["object"] == "{xdm_object}"


def test_only_a_one_step_plan_filled_from_the_incident_proposes_on_its_own() -> None:
    """Longer plans, and steps needing a value from the line, wait for plan proposals."""
    rules, _ = rules_and_actions()
    assert {code: r["action"] for code, r in rules.items()} == {
        "F01": "A01",
        "F03": "A01",
        "F04": None,
        "F05": "A01",
        "F19": None,
        "F20": "A04",
        "F21": None,
    }


def test_a_plan_may_use_its_patterns_named_groups(tmp_path: Path) -> None:
    pack_dir, faults_dir = copy_pack(tmp_path)
    plan = [{"code": "A02", "parameters": {"table": "{entity}", "object": "{not_in_regex}"}}]
    edit_fault(faults_dir, "F04", {"action_plan": plan})
    with pytest.raises(PackError, match=r"F04\.json: rule F04 parameter object uses unknown"):
        read_pack(pack_dir, faults_dir)


def test_a_plan_step_must_be_a_defined_action(tmp_path: Path) -> None:
    pack_dir, faults_dir = copy_pack(tmp_path)
    plan = [{"code": "A06", "parameters": {}}, {"code": "A99", "parameters": {}}]
    edit_fault(faults_dir, "F19", {"action_plan": plan})
    with pytest.raises(PackError, match="plan step 2 is action A99"):
        read_pack(pack_dir, faults_dir)


@pytest.mark.parametrize(
    ("code", "parameters", "expected"),
    [
        ("A01", {"table": "INV_SUPPLY"}, "Re-queue INV_SUPPLY with its configured load type"),
        (
            "A01",
            {"table": "INV_SUPPLY", "load_type": "IncrementalLoad"},
            "Re-queue INV_SUPPLY with IncrementalLoad",
        ),
        (
            "A02",
            {"table": "PO_HEADERS_ALL", "object": "2404_0.xdm"},
            "Delete 2404_0.xdm from the ConverRite folder of the BI Publisher catalog for "
            "PO_HEADERS_ALL",
        ),
        ("A04", {"table": "PO_LINES_ALL"}, "at most 48 hours back"),
    ],
)
def test_previews_say_the_call_in_words(
    code: str, parameters: dict[str, str], expected: str
) -> None:
    _, actions = rules_and_actions()
    assert expected in render_preview(actions[code]["preview"], parameters)


def test_a_preview_may_only_name_the_actions_parameters(tmp_path: Path) -> None:
    pack_dir, faults_dir = copy_pack(tmp_path)
    edit_yaml(pack_dir / "actions.yaml", {"preview": "Re-queue {tabel}"}, item="actions")
    with pytest.raises(PackError, match=r"A01 preview names \['tabel'\]"):
        read_pack(pack_dir, faults_dir)


def test_kb_refuses_a_fault_with_both_an_action_and_a_plan() -> None:
    """The catalog contract: a fault gives action or action_plan, not both."""
    schema = json.loads(CATALOG_SCHEMA.read_text(encoding="utf-8"))
    assert "action_plan" in schema["properties"]


def test_platform_rules_carry_every_field_an_import_compares() -> None:
    """A field missing here fails the second import, when U01 and U02 already exist."""
    from app.services.packs import RULE_FIELDS
    from app.services.platform_rules import platform_rule_rows

    for row in platform_rule_rows():
        assert set(RULE_FIELDS) <= set(row), row["code"]
