"""Machine-readable contracts, generated from the code (TRD P9: contracts first).

* ``schemas/openapi/kb.json``: the REST API, from the FastAPI app;
* ``schemas/knowledge/*.schema.json``: the structured record formats producers push
  (fix history, incidents, catalog items, log templates), from their Pydantic models.

CI regenerates them and fails on any difference with what is committed, so an API or record
change cannot merge without its contract change being reviewed.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from aegis_kb.config import Settings
from aegis_kb.parsing.records import RECORD_MODELS


def openapi_spec() -> dict[str, Any]:
    from aegis_kb.api.app import create_app

    spec: dict[str, Any] = create_app(settings=Settings(env="local")).openapi()
    return spec


def record_schemas() -> dict[str, dict[str, Any]]:
    return {name: model.model_json_schema() for name, model in sorted(RECORD_MODELS.items())}


def dumps(doc: dict[str, Any]) -> str:
    return json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def expected_files() -> dict[str, str]:
    """Relative path (from the repository's `schemas/` directory) -> file content."""
    files = {"openapi/kb.json": dumps(openapi_spec())}
    for name, schema in record_schemas().items():
        files[f"knowledge/{name}.schema.json"] = dumps(schema)
    return files


def write_contracts(schemas_dir: Path) -> list[Path]:
    written = []
    for rel, content in expected_files().items():
        path = schemas_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="\n")
        written.append(path)
    return written


def check_contracts(schemas_dir: Path) -> list[str]:
    """Names of committed contract files that are missing or differ from what the code generates."""
    stale = []
    for rel, content in expected_files().items():
        path = schemas_dir / rel
        if not path.is_file() or path.read_bytes().replace(b"\r\n", b"\n") != content.encode("utf-8"):
            stale.append(rel)
    return stale
