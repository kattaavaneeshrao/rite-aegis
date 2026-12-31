"""Check that contracts/sdlc-service.v1.yaml is valid OpenAPI 3.1 and that every $ref in it resolves.

    pip install pyyaml openapi-spec-validator
    python scripts/validate_contract.py
"""

from __future__ import annotations

import sys
from pathlib import Path

import yaml
from openapi_spec_validator import validate

CONTRACT = Path(__file__).resolve().parents[1] / "contracts" / "sdlc-service.v1.yaml"


def main() -> int:
    spec = yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))
    validate(spec)  # raises with the failing path if the document is not valid OpenAPI
    paths = sum(1 for item in spec["paths"].values() for m in item if m in {"get", "post", "put", "patch", "delete"})
    print(f"{CONTRACT.name}: valid OpenAPI {spec['openapi']}, {paths} operations, "
          f"{len(spec['components']['schemas'])} schemas, {len(spec.get('webhooks', {}))} webhook")
    return 0


if __name__ == "__main__":
    sys.exit(main())
