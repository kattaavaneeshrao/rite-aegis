"""Knowledge connectors and record helpers."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from aegis_kb.domain import DocFormat, DocType, RawDocument, Source, SourceKind
from aegis_kb.errors import ValidationFailed
from aegis_kb.sources.base import KnowledgeConnector, Listing
from aegis_kb.sources.filesystem import FilesystemConnector
from aegis_kb.sources.git import GitConnector

# kind of record -> (source kind that accepts it, parser format, doc type, id field)
RECORD_KINDS: dict[str, tuple[SourceKind, DocFormat, DocType, str]] = {
    "fix": (SourceKind.FIX_HISTORY, DocFormat.FIX_RECORD, DocType.FIX, "fix_id"),
    "incident": (SourceKind.INCIDENT, DocFormat.INCIDENT_RECORD, DocType.INCIDENT, "incident_id"),
    "catalog": (SourceKind.CATALOG, DocFormat.CATALOG_ITEM, DocType.CATALOG, "item_id"),
    "log_template": (SourceKind.LOG_TEMPLATE, DocFormat.LOG_TEMPLATE, DocType.TEMPLATE, "template_id"),
    "jira": (SourceKind.JIRA, DocFormat.JIRA, DocType.JIRA, "key"),
}


def record_to_raw(
    kind: str, payload: dict[str, Any], *, component_ids: list[str] | None = None
) -> RawDocument:
    """Wrap a structured record pushed through the API (fix history, incidents, catalogs, ...)."""
    if kind not in RECORD_KINDS:
        raise ValidationFailed(f"unknown record kind {kind!r}; expected one of {sorted(RECORD_KINDS)}")
    _, fmt, doc_type, id_field = RECORD_KINDS[kind]
    ref = payload.get(id_field)
    if not ref or not isinstance(ref, str):
        raise ValidationFailed(f"record is missing its id field {id_field!r}")
    return RawDocument(
        external_ref=f"{kind}:{ref}",
        content=json.dumps(payload, sort_keys=True, default=str).encode(),
        format=fmt,
        doc_type=doc_type,
        component_ids=component_ids or ([str(payload["component"])] if payload.get("component") else []),
        entity_ids=[str(payload["entity_id"])] if payload.get("entity_id") else [],
    )


def build_connector(source: Source, allowed_roots: list[Path]) -> KnowledgeConnector:
    if source.kind is SourceKind.FILESYSTEM:
        return FilesystemConnector(source, allowed_roots)
    if source.kind is SourceKind.GIT:
        return GitConnector(source, allowed_roots)
    raise ValidationFailed(
        f"sources of kind {source.kind.value!r} are fed by pushing documents through the API, "
        "not by a pull connector (Confluence, SharePoint and Jira pull connectors are not in this release)"
    )


__all__ = ["RECORD_KINDS", "KnowledgeConnector", "Listing", "build_connector", "record_to_raw"]
