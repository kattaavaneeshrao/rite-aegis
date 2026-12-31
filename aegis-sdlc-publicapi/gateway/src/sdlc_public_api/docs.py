"""The docs page: the contract as this gateway serves it, shown in Swagger UI at /docs."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

TITLE = "SDLC Public API"

_SUMMARY = "The only way between Aegis and the SDLC service."

_DESCRIPTION = """\
Aegis and the SDLC service never call each other directly. Each signs its requests with its own Ed25519 key; this gateway \
checks the signature, runs its own checks, and sends the request on signed with its key (`iss` `public-api`). Every call \
except the health check and the key set needs `Authorization: Bearer <token>`, a single-use token that lives at most \
60 seconds and is bound to the request body.

"""

_TAGS: list[dict[str, str]] = [
    {"name": "Work items", "description": "Aegis calls these; the gateway forwards them to the SDLC service."},
    {
        "name": "Repositories",
        "description": "Aegis registers, checks and removes its code repositories; the SDLC service stores them and the gateway updates its allow-list.",
    },
    {"name": "Incidents", "description": "Aegis calls these; the gateway forwards them to the SDLC service."},
    {"name": "Events", "description": "Aegis pulls the SDLC service's events through the gateway."},
    {"name": "Calls to Aegis", "description": "The SDLC service calls these; the gateway forwards them to Aegis."},
    {"name": "Gateway", "description": "Answered by the gateway itself."},
]

# The SDLC service's own readiness check: the gateway does not route it.
_NOT_ROUTED = {"/readyz"}
_METHODS = {"get", "post", "put", "patch", "delete"}


def _tag(path: str) -> str:
    if path.startswith("/v1/work-items"):
        return "Work items"
    if path.startswith("/v1/repositories/"):
        return "Repositories"
    if path.startswith("/v1/incidents/"):
        return "Incidents"
    if path == "/v1/events":
        return "Events"
    if path.startswith("/api/v1/"):
        return "Calls to Aegis"
    return "Gateway"


def gateway_document(contract: Path) -> dict[str, Any]:
    """Read the contract and present it as this gateway: its name, its address, its routes in groups."""
    document: dict[str, Any] = yaml.safe_load(contract.read_text(encoding="utf-8"))
    info = document["info"]
    notes = str(info.get("description", "")).strip()
    info["title"] = TITLE
    info["summary"] = _SUMMARY
    info["description"] = (
        _DESCRIPTION + f"<details><summary>The full contract notes</summary>\n\n{notes}\n\n</details>\n"
    )
    document["servers"] = [{"url": "/", "description": "This gateway"}]
    document["tags"] = _TAGS
    paths = {path: item for path, item in document["paths"].items() if path not in _NOT_ROUTED}
    for path, item in paths.items():
        for method, operation in item.items():
            if method in _METHODS:
                operation["tags"] = [_tag(path)]
    if "/.well-known/jwks.json" in paths:
        paths["/.well-known/jwks.json"]["get"]["summary"] = "The gateway's public signing keys"
    document["paths"] = paths
    return document
