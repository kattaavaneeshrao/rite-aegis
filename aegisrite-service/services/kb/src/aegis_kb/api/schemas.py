"""Request and response models of the REST contract (OpenAPI is generated from these)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from aegis_kb.domain import (
    DocStatus,
    DocType,
    DocumentRecord,
    IncidentContext,
    RunStatus,
    SearchFilters,
    SearchProfile,
    Source,
    SourceKind,
    SyncRun,
)


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Problem(BaseModel):
    """RFC 9457 problem details."""

    type: str = "about:blank"
    title: str
    status: int
    code: str
    detail: str
    trace_id: str | None = None
    errors: list[dict[str, Any]] | None = None


# ------------------------------------------------------------------------------- sources


class SourceCreate(_In):
    name: str = Field(min_length=1, max_length=200)
    kind: SourceKind
    config: dict[str, Any] = Field(default_factory=dict)
    default_acl_groups: list[str] = Field(default_factory=list, max_length=100)
    sensitivity: int = Field(default=1, ge=1, le=3)

    @field_validator("default_acl_groups")
    @classmethod
    def _groups(cls, v: list[str]) -> list[str]:
        return sorted({g.strip() for g in v if g.strip()})


class SourceUpdate(_In):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    config: dict[str, Any] | None = None
    default_acl_groups: list[str] | None = Field(default=None, max_length=100)
    sensitivity: int | None = Field(default=None, ge=1, le=3)
    paused: bool | None = None


class SourceOut(BaseModel):
    source_id: uuid.UUID
    product_id: uuid.UUID
    name: str
    kind: SourceKind
    config: dict[str, Any]
    default_acl_groups: list[str]
    sensitivity: int
    paused: bool
    last_sync_at: datetime | None
    created_at: datetime
    documents: dict[str, int] = Field(default_factory=dict, description="document count by status")

    @classmethod
    def of(cls, s: Source, counts: dict[str, int] | None = None) -> SourceOut:
        return cls(
            source_id=s.source_id,
            product_id=s.product_id,
            name=s.name,
            kind=s.kind,
            config=s.config,
            default_acl_groups=s.default_acl_groups,
            sensitivity=s.sensitivity,
            paused=s.paused,
            last_sync_at=s.last_sync_at,
            created_at=s.created_at,
            documents=counts or {},
        )


class SyncRequest(_In):
    full: bool = Field(
        default=False, description="ignore unchanged-content shortcuts and re-process everything"
    )


class RunOut(BaseModel):
    run_id: uuid.UUID
    source_id: uuid.UUID
    status: RunStatus
    trigger: str
    requested_by: str | None
    full_resync: bool
    counters: dict[str, int]
    error: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    coalesced: bool = Field(
        default=False, description="an earlier queued/running run already covers this request"
    )

    @classmethod
    def of(cls, r: SyncRun, *, coalesced: bool = False) -> RunOut:
        return cls(
            run_id=r.run_id,
            source_id=r.source_id,
            status=r.status,
            trigger=r.trigger,
            requested_by=r.requested_by,
            full_resync=r.full_resync,
            counters=r.counters,
            error=r.error,
            created_at=r.created_at,
            started_at=r.started_at,
            finished_at=r.finished_at,
            coalesced=coalesced,
        )


# ------------------------------------------------------------------------------- documents


class DocumentOut(BaseModel):
    document_id: uuid.UUID
    source_id: uuid.UUID
    external_ref: str
    doc_type: DocType
    title: str | None
    url: str | None
    status: DocStatus
    quarantine_reason: str | None
    acl_groups: list[str]
    sensitivity: int
    chunk_count: int
    attempts: int
    last_error: str | None
    version: str | None
    embed_model: str | None
    redaction_version: str | None
    redactions: dict[str, int] = Field(default_factory=dict)
    indexed_at: datetime | None
    updated_at: datetime

    @classmethod
    def of(cls, d: DocumentRecord) -> DocumentOut:
        return cls(
            document_id=d.document_id,
            source_id=d.source_id,
            external_ref=d.external_ref,
            doc_type=d.doc_type,
            title=d.title,
            url=d.url,
            status=d.status,
            quarantine_reason=d.quarantine_reason,
            acl_groups=d.acl_groups,
            sensitivity=d.sensitivity,
            chunk_count=d.chunk_count,
            attempts=d.attempts,
            last_error=d.last_error,
            version=d.version,
            embed_model=d.embed_model,
            redaction_version=d.redaction_version,
            redactions=d.metadata.get("redactions", {}),
            indexed_at=d.indexed_at,
            updated_at=d.updated_at,
        )


class DocumentPageOut(BaseModel):
    items: list[DocumentOut]
    next_cursor: str | None


class IngestResultOut(BaseModel):
    external_ref: str
    document_id: uuid.UUID | None
    outcome: str
    chunks: int = 0
    reason: str | None = None


class RecordsIn(_In):
    kind: str = Field(description="fix | incident | catalog | log_template | jira")
    acl_groups: list[str] = Field(min_length=1, max_length=100, description="who may see these records")
    sensitivity: int = Field(default=1, ge=1, le=3)
    records: list[dict[str, Any]] = Field(min_length=1, max_length=200)


class RecordsOut(BaseModel):
    source_id: uuid.UUID
    results: list[IngestResultOut]


class ReleaseOut(BaseModel):
    document_id: uuid.UUID
    released: bool
    next_step: str


class RetryOut(BaseModel):
    reset: int


# ------------------------------------------------------------------------------- search


class SearchIn(_In):
    query: str = Field(min_length=1, max_length=4_000)
    profile: SearchProfile = SearchProfile.ASK
    filters: SearchFilters = Field(default_factory=SearchFilters)
    incident: IncidentContext | None = None
    top_k: int | None = Field(default=None, ge=1, le=50)
    context_token_budget: int | None = Field(default=None, ge=500, le=100_000)
    include_low_relevance: bool = False


class SimilarIn(_In):
    rule_id: str | None = None
    log_template_id: str | None = None
    entity_id: str | None = None
    component: str | None = None
    error_text: str | None = Field(default=None, max_length=8_000)
    limit: int = Field(default=5, ge=1, le=20)


class StatsOut(BaseModel):
    sources: int
    documents: dict[str, int]
    vectors: int
    embed_model: str
    vector_generation: str


class ReadyOut(BaseModel):
    status: str
    checks: dict[str, str]
