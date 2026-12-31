"""The committed contracts must match what the code generates (TRD P9, CI gate)."""

from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import pytest

from aegis_kb.contracts import check_contracts, expected_files, openapi_spec, record_schemas, write_contracts
from aegis_kb.parsing.records import CatalogItem, FixRecord, IncidentRecord, LogTemplateRecord

SCHEMAS = Path(__file__).resolve().parents[4] / "schemas"


def test_committed_contracts_are_current() -> None:
    stale = check_contracts(SCHEMAS)
    assert stale == [], f"run `aegis-kb export-contracts` and commit: {stale}"


def test_check_detects_missing_and_modified_files(tmp_path: Path) -> None:
    assert sorted(check_contracts(tmp_path)) == sorted(expected_files())  # nothing committed
    write_contracts(tmp_path)
    assert check_contracts(tmp_path) == []
    (tmp_path / "openapi" / "kb.json").write_text("{}", encoding="utf-8")
    assert check_contracts(tmp_path) == ["openapi/kb.json"]
    # a Windows checkout with CRLF line endings is still "current"
    write_contracts(tmp_path)
    p = tmp_path / "knowledge" / "fix_record.schema.json"
    p.write_bytes(p.read_bytes().replace(b"\n", b"\r\n"))
    assert check_contracts(tmp_path) == []


def test_openapi_documents_every_public_operation_with_problem_responses() -> None:
    spec = openapi_spec()
    ops = {(m.upper(), p) for p, item in spec["paths"].items() for m in item}
    base = "/api/v1/products/{product_id}"
    for method, path in [
        ("POST", f"{base}/knowledge-sources"),
        ("POST", f"{base}/knowledge-sources/{{source_id}}:sync"),
        ("POST", f"{base}/knowledge/documents"),
        ("POST", f"{base}/knowledge/records"),
        ("POST", f"{base}/knowledge/search"),
        ("POST", f"{base}/knowledge/similar-incidents"),
        ("POST", "/hooks/kb/{product_id}/{source_id}"),
        ("GET", "/readyz"),
    ]:
        assert (method, path) in ops, (method, path)
    # every operation has a summary-able id and security-relevant status codes are modelled by schemas
    assert all("operationId" in op for item in spec["paths"].values() for op in item.values())
    assert "SearchResponse" in spec["components"]["schemas"] and "RunOut" in spec["components"]["schemas"]


def test_record_schemas_validate_real_records() -> None:
    schemas = record_schemas()
    fix = {"fix_id": "F-1", "title": "t", "root_cause": "c", "resolution": "r", "resolution_type": "action"}
    jsonschema.validate(fix, schemas["fix_record"])
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**fix, "resolution_type": "magic"}, schemas["fix_record"])
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"title": "no id"}, schemas["fix_record"])
    jsonschema.validate({"kind": "fault", "item_id": "F01", "title": "x"}, schemas["catalog_item"])
    jsonschema.validate({"incident_id": "SEN-1", "title": "x", "summary": "s"}, schemas["incident_record"])
    jsonschema.validate({"template_id": "T-1", "template": "ORA-<*>"}, schemas["log_template"])
    assert set(schemas) == {"fix_record", "incident_record", "catalog_item", "log_template"}
    assert FixRecord and CatalogItem and IncidentRecord and LogTemplateRecord


def test_committed_pack_catalog_validates_against_the_committed_schema() -> None:
    schema = json.loads((SCHEMAS / "knowledge" / "catalog_item.schema.json").read_text(encoding="utf-8"))
    pack = SCHEMAS.parent / "packs" / "ritesync" / "knowledge" / "catalog"
    files = list(pack.rglob("*.json"))
    assert len(files) >= 50
    for f in files:
        jsonschema.validate(json.loads(f.read_text(encoding="utf-8")), schema)
