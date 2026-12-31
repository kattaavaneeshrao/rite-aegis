"""Audit events. The tamper-evident ledger belongs to `aegis-audit` (TRD 16.6); this service only
emits events through a sink, so wiring the real ledger later does not touch the pipeline."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from typing import Any, Protocol

from aegis_kb.observability import current_trace_id

log = logging.getLogger("aegis_kb.audit")


class AuditEvent:
    SOURCE_CREATED = "KB_SOURCE_CREATED"
    SOURCE_UPDATED = "KB_SOURCE_UPDATED"
    SOURCE_DELETED = "KB_SOURCE_DELETED"
    SYNC_REQUESTED = "KB_SYNC_REQUESTED"
    DOCUMENT_INDEXED = "KB_DOCUMENT_INDEXED"
    DOCUMENT_QUARANTINED = "KB_DOCUMENT_QUARANTINED"
    DOCUMENT_DELETED = "KB_DOCUMENT_DELETED"
    DOCUMENT_ACL_CHANGED = "KB_DOCUMENT_ACL_CHANGED"
    DOCUMENT_DEAD = "KB_DOCUMENT_DEAD"
    SEARCH_DENIED = "KB_SEARCH_DENIED"
    WEBHOOK_RECEIVED = "KB_WEBHOOK_RECEIVED"


@dataclass
class Event:
    name: str
    product_id: uuid.UUID | None
    actor: str
    subject_id: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)


class AuditSink(Protocol):
    def emit(self, event: Event) -> None: ...


class LogAuditSink:
    def emit(self, event: Event) -> None:
        log.info(
            event.name,
            extra={
                "audit": True,
                "product_id": str(event.product_id) if event.product_id else None,
                "actor": event.actor,
                "subject_id": event.subject_id,
                "detail": event.detail,
                "trace_id_audit": current_trace_id(),
            },
        )


class MemoryAuditSink:
    def __init__(self) -> None:
        self.events: list[Event] = []

    def emit(self, event: Event) -> None:
        self.events.append(event)

    def names(self) -> list[str]:
        return [e.name for e in self.events]
