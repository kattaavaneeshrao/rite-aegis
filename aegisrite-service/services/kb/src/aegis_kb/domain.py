"""Domain model shared by every stage of the pipeline.

Pipeline data flow (TRD 8.2), each arrow is a module boundary:

    Source --list/fetch--> RawDocument --parse--> ParsedDocument --redact--> (same, redacted)
        --chunk--> Chunk[] --embed--> EmbeddedChunk[] --upsert--> VectorStore (+ metadata in PostgreSQL)
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from enum import IntEnum, StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from aegis_kb import ids


class DocType(StrEnum):
    RUNBOOK = "runbook"
    MANUAL = "manual"
    FIX = "fix"
    INCIDENT = "incident"
    CODE = "code"
    JIRA = "jira"
    TEMPLATE = "template"  # Drain log templates
    CATALOG = "catalog"  # rules, actions, detectors, Component Vault docs


class SourceKind(StrEnum):
    """TRD 11.1 lists confluence | git | jira | upload | fix_history | incident | catalog."""

    CONFLUENCE = "confluence"
    SHAREPOINT = "sharepoint"
    GIT = "git"
    JIRA = "jira"
    UPLOAD = "upload"
    FILESYSTEM = "filesystem"
    FIX_HISTORY = "fix_history"
    INCIDENT = "incident"
    CATALOG = "catalog"
    LOG_TEMPLATE = "log_template"


class DocFormat(StrEnum):
    MARKDOWN = "markdown"
    HTML = "html"
    PDF = "pdf"
    DOCX = "docx"
    LATEX = "latex"
    CODE = "code"
    TEXT = "text"
    JIRA = "jira"
    FIX_RECORD = "fix_record"
    INCIDENT_RECORD = "incident_record"
    CATALOG_ITEM = "catalog_item"
    LOG_TEMPLATE = "log_template"


class DocStatus(StrEnum):
    INDEXED = "indexed"
    QUARANTINED = "quarantined"  # held for human review; nothing indexed
    FAILED = "failed"  # retried on the next sync
    DEAD = "dead"  # failed max_attempts times; waits for content change or manual retry
    DELETED = "deleted"  # tombstone: chunks removed, row kept for audit


class Sensitivity(IntEnum):
    INTERNAL = 1
    CONFIDENTIAL = 2
    RESTRICTED = 3


class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class BlockKind(StrEnum):
    HEADING = "heading"
    PARAGRAPH = "paragraph"
    LIST = "list"
    TABLE = "table"  # rendered as a markdown table; never split mid-row unless oversized
    CODE = "code"
    QUOTE = "quote"


def utcnow() -> datetime:
    return datetime.now(UTC)


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)


class Block(_Model):
    kind: BlockKind
    text: str
    level: int = 0  # heading level 1..6


class ParsedDocument(_Model):
    title: str | None = None
    blocks: list[Block]
    metadata: dict[str, Any] = Field(default_factory=dict)


class RawDocument(_Model):
    """What a connector hands to the pipeline: bytes plus the identity and ACL of the source."""

    external_ref: str  # stable id at the source: page id, repo path, issue key, fix id
    content: bytes
    format: DocFormat
    doc_type: DocType
    title: str | None = None
    url: str | None = None
    version: str | None = None  # source version: page version, commit sha, ...
    revision: str | None = None  # cheap change token (mtime+size, blob sha) to skip fetches
    acl_groups: list[str] = Field(default_factory=list)  # empty => source defaults apply
    sensitivity: int | None = None  # declared level; None => source default
    updated_at: datetime = Field(default_factory=utcnow)
    component_ids: list[str] = Field(default_factory=list)
    entity_ids: list[str] = Field(default_factory=list)
    extra: dict[str, Any] = Field(default_factory=dict)  # payload keys: rule_id, template_id, ...


class DocumentRef(_Model):
    """A lightweight listing entry, so unchanged documents are skipped without being fetched."""

    external_ref: str
    revision: str | None = None
    updated_at: datetime | None = None


class Source(_Model):
    source_id: uuid.UUID = Field(default_factory=ids.uuid7)
    product_id: uuid.UUID
    name: str = Field(min_length=1, max_length=200)
    kind: SourceKind
    config: dict[str, Any] = Field(default_factory=dict)
    default_acl_groups: list[str] = Field(default_factory=list)
    sensitivity: int = Sensitivity.INTERNAL
    paused: bool = False
    cursor: dict[str, Any] | None = None
    last_sync_at: datetime | None = None
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)
    deleted_at: datetime | None = None

    @field_validator("sensitivity")
    @classmethod
    def _range(cls, v: int) -> int:
        if not 1 <= v <= 3:
            raise ValueError("sensitivity must be 1 (internal), 2 (confidential) or 3 (restricted)")
        return v


class DocumentRecord(_Model):
    """PostgreSQL metadata row for one document (the chunks live in the vector store)."""

    document_id: uuid.UUID
    product_id: uuid.UUID
    source_id: uuid.UUID
    external_ref: str
    doc_type: DocType
    title: str | None = None
    url: str | None = None
    content_sha: str | None = None
    source_revision: str | None = None
    version: str | None = None
    acl_groups: list[str] = Field(default_factory=list)
    sensitivity: int = Sensitivity.INTERNAL
    status: DocStatus = DocStatus.INDEXED
    quarantine_reason: str | None = None
    pipeline_fingerprint: str | None = None
    chunk_count: int = 0
    embed_model: str | None = None
    embed_version: int | None = None
    redaction_version: str | None = None
    attempts: int = 0
    last_error: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    indexed_at: datetime | None = None
    updated_at: datetime = Field(default_factory=utcnow)
    deleted_at: datetime | None = None


class Chunk(_Model):
    """One retrievable unit. `content` is redacted text; the embedding input is `embed_text`."""

    chunk_id: uuid.UUID
    product_id: uuid.UUID
    source_id: uuid.UUID
    document_id: uuid.UUID
    ordinal: int
    doc_type: DocType
    content: str
    heading_path: str = ""
    token_count: int = 0
    component_ids: list[str] = Field(default_factory=list)
    entity_ids: list[str] = Field(default_factory=list)
    acl_groups: list[str]
    sensitivity: int = Sensitivity.INTERNAL
    title: str | None = None
    url: str | None = None
    version: str | None = None
    external_ref: str = ""
    updated_at: datetime = Field(default_factory=utcnow)
    extra: dict[str, Any] = Field(default_factory=dict)

    @property
    def embed_text(self) -> str:
        """Heading path is prepended for embedding and keyword indexing (TRD 10.1)."""
        return f"{self.heading_path}\n{self.content}" if self.heading_path else self.content


class EmbeddedChunk(_Model):
    chunk: Chunk
    dense: list[float]
    sparse_indices: list[int]
    sparse_values: list[float]
    embed_model: str
    embed_version: int
    redaction_version: str
    document_version: str  # fingerprint of this ingest; old chunks of a document are removed by it


class SyncRun(_Model):
    """One execution of a source sync, claimed by a worker (a Temporal workflow later)."""

    run_id: uuid.UUID = Field(default_factory=ids.uuid7)
    product_id: uuid.UUID
    source_id: uuid.UUID
    status: RunStatus = RunStatus.QUEUED
    trigger: str = "api"  # api | webhook | cli
    requested_by: str | None = None
    full_resync: bool = False  # ignore cursors and unchanged-hash shortcuts
    counters: dict[str, int] = Field(default_factory=dict)
    error: str | None = None
    attempts: int = 0
    worker_id: str | None = None
    created_at: datetime = Field(default_factory=utcnow)
    started_at: datetime | None = None
    heartbeat_at: datetime | None = None
    finished_at: datetime | None = None


class IdempotencyRecord(_Model):
    scope: str
    key: str
    request_sha: str
    status_code: int
    response: dict[str, Any] | None = None
    created_at: datetime = Field(default_factory=utcnow)


# ---------------------------------------------------------------------------------------------
# Retrieval contracts
# ---------------------------------------------------------------------------------------------


class CallerContext(_Model):
    """Verified identity of the caller. Built only from a validated token, never from a request body."""

    subject: str
    product_ids: frozenset[uuid.UUID] = frozenset()
    groups: frozenset[str] = frozenset()
    max_sensitivity: int = Sensitivity.CONFIDENTIAL
    scopes: frozenset[str] = frozenset()

    def has_scope(self, scope: str) -> bool:
        return scope in self.scopes or "kb.admin" in self.scopes


class IncidentContext(_Model):
    """Incident-driven retrieval needs no model call to rewrite the query (TRD 10.3 step 2)."""

    rule_id: str | None = None
    entity_id: str | None = None
    component: str | None = None
    error_template: str | None = None
    log_template_id: str | None = None


class SearchFilters(_Model):
    doc_types: list[DocType] = Field(default_factory=list)
    component_ids: list[str] = Field(default_factory=list)
    entity_ids: list[str] = Field(default_factory=list)
    updated_after: datetime | None = None


class SearchProfile(StrEnum):
    ASK = "ask"  # top 8
    FIX_SUGGESTION = "fix_suggestion"  # top 12


class SearchRequest(_Model):
    product_id: uuid.UUID
    query: str = Field(min_length=1, max_length=4_000)
    profile: SearchProfile = SearchProfile.ASK
    filters: SearchFilters = Field(default_factory=SearchFilters)
    incident: IncidentContext | None = None
    top_k: int | None = Field(default=None, ge=1, le=50)
    context_token_budget: int | None = Field(default=None, ge=500, le=100_000)
    # Search screens may want weak matches; answer generation must not (the default): when fewer
    # than `min_relevant_passages` clear the relevance bar the response is empty and flagged.
    include_low_relevance: bool = False


class Passage(_Model):
    citation_id: str  # "c1", "c2", ... stable inside one response
    chunk_id: uuid.UUID
    document_id: uuid.UUID
    external_ref: str
    title: str | None
    url: str | None
    version: str | None
    doc_type: DocType
    heading_path: str
    content: str
    token_count: int
    score: float  # final score: rerank score when available, else fused score
    dense_score: float | None = None
    rerank_score: float | None = None
    matched_by: list[str] = Field(default_factory=list)  # "vector", "keyword"


class SearchStats(_Model):
    vector_hits: int = 0
    keyword_hits: int = 0
    fused: int = 0
    reranked: bool = False
    degraded: list[str] = Field(default_factory=list)  # e.g. ["reranker_unavailable"]
    embed_model: str = ""
    timings_ms: dict[str, float] = Field(default_factory=dict)


class SearchResponse(_Model):
    passages: list[Passage]
    insufficient_evidence: bool
    stats: SearchStats
    trace_id: str | None = None


class SimilarIncidentRequest(_Model):
    product_id: uuid.UUID
    rule_id: str | None = None
    log_template_id: str | None = None
    entity_id: str | None = None
    component: str | None = None
    error_text: str | None = None
    limit: int = Field(default=5, ge=1, le=20)


class SimilarIncident(_Model):
    document_id: uuid.UUID
    external_ref: str
    title: str | None
    url: str | None
    score: float
    key_score: float
    vector_score: float
    reasons: list[str]
    summary: str
    resolution_type: str | None = None
    verification_outcome: str | None = None
