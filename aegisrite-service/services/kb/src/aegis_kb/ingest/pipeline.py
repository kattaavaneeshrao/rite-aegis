"""The ingestion pipeline: one document in, one searchable, redacted, access-controlled index entry out.

    fetch (connector) -> store raw -> parse -> redact -> [quarantine?] -> chunk -> enrich
        -> embed (cached) -> upsert -> supersede old chunks -> record

Properties the tests pin down (TRD 8.2, P2, P7):

* unchanged content is skipped (content hash + pipeline fingerprint), so re-syncs cost only what changed;
* an ACL-only change updates the index without re-embedding;
* redaction runs *before* chunking, embedding and indexing; no unredacted text reaches the vector store;
* a document with no ACL, a private key, or many secrets is quarantined and any older chunks are removed
  (fail closed);
* a failing document never blocks the others; transient infrastructure failures do not burn its retry budget;
* re-ingesting is idempotent: chunk ids are deterministic, stale chunks are deleted afterwards.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from aegis_kb import ids
from aegis_kb.audit import AuditEvent, AuditSink, Event, LogAuditSink
from aegis_kb.chunking import CHUNKER_VERSION, ChunkingConfig, chunker_for
from aegis_kb.chunking.base import ChunkDraft
from aegis_kb.chunking.tokens import DEFAULT_COUNTER, TokenCounter
from aegis_kb.config import Settings
from aegis_kb.db.repo import MetadataRepo
from aegis_kb.domain import (
    Block,
    Chunk,
    DocStatus,
    DocumentRecord,
    EmbeddedChunk,
    ParsedDocument,
    RawDocument,
    Source,
    utcnow,
)
from aegis_kb.embedding import SPARSE_VERSION, Embedder, Priority, encode_document
from aegis_kb.errors import DependencyUnavailable, ParseError, UnsupportedFormat, ValidationFailed
from aegis_kb.observability import INGEST_CHUNKS, INGEST_DOCS, INGEST_SECONDS, REDACTIONS
from aegis_kb.parsing import PARSER_VERSION, parse_document
from aegis_kb.redaction import RedactionResult, Redactor
from aegis_kb.storage import ObjectStore, raw_key
from aegis_kb.vectorstore import VectorStore

log = logging.getLogger(__name__)

MAX_CHUNKS_PER_DOCUMENT = 5_000
_MAX_IDS = 64
_MAX_ID_LEN = 200


class Outcome(StrEnum):
    INDEXED = "indexed"
    UNCHANGED = "unchanged"
    ACL_UPDATED = "acl_updated"
    QUARANTINED = "quarantined"
    FAILED = "failed"
    DEAD = "dead"
    DELETED = "deleted"


@dataclass
class IngestResult:
    outcome: Outcome
    external_ref: str
    document_id: Any = None
    chunks: int = 0
    reason: str | None = None
    infrastructure_failure: bool = False  # the model/vector store/database is down, not the document
    redactions: dict[str, int] = field(default_factory=dict)


class IngestPipeline:
    def __init__(
        self,
        settings: Settings,
        *,
        store: VectorStore,
        embedder: Embedder,
        repo: MetadataRepo,
        objects: ObjectStore | None = None,
        audit: AuditSink | None = None,
        counter: TokenCounter = DEFAULT_COUNTER,
    ) -> None:
        self._s = settings
        self._store = store
        self._embedder = embedder
        self._repo = repo
        self._objects = objects if settings.store_raw else None
        self._audit = audit or LogAuditSink()
        self._counter = counter
        self._chunk_cfg = ChunkingConfig(
            min_tokens=settings.chunk_min_tokens,
            max_tokens=settings.chunk_max_tokens,
            overlap_ratio=settings.chunk_overlap_ratio,
        )
        self._default_redactor = Redactor()
        self._redactors: dict[str, Redactor] = {}

    # ------------------------------------------------------------------ configuration

    def redactor_for(self, source: Source) -> Redactor:
        """Product-specific masked columns and patterns come from the source config (TRD 8.1 step 4)."""
        cfg = source.config.get("redaction")
        if not cfg:
            return self._default_redactor
        key = repr(sorted((k, repr(v)) for k, v in cfg.items()))
        if key not in self._redactors:
            self._redactors[key] = Redactor(
                masked_columns=cfg.get("masked_columns") or (),
                extra_patterns=cfg.get("extra_patterns") or None,
            )
        return self._redactors[key]

    def fingerprint(self, redactor: Redactor) -> str:
        """Anything that changes what ends up in the index. A change re-indexes unchanged documents."""
        c = self._chunk_cfg
        parts = [
            redactor.fingerprint,
            CHUNKER_VERSION,
            PARSER_VERSION,
            SPARSE_VERSION,
            self._embedder.model,
            str(self._embedder.version),
            f"{c.min_tokens}/{c.max_tokens}/{c.overlap_ratio}",
        ]
        return hashlib.sha256("|".join(parts).encode()).hexdigest()[:32]

    @staticmethod
    def effective_acl(source: Source, raw: RawDocument) -> tuple[list[str], bool]:
        """Connector-provided ACL wins; otherwise the source default. Front matter never widens access."""
        if raw.acl_groups:
            return sorted(set(raw.acl_groups)), False
        return sorted(set(source.default_acl_groups)), True

    # ------------------------------------------------------------------ ingest one document

    async def ingest(
        self, source: Source, raw: RawDocument, *, force: bool = False, actor: str = "system"
    ) -> IngestResult:
        started = time.monotonic()
        redactor = self.redactor_for(source)
        fp = self.fingerprint(redactor)
        doc_id = ids.document_id(source.source_id, raw.external_ref)
        sha = ids.sha256_hex(raw.content)
        existing = await self._repo.get_document(source.product_id, doc_id)
        try:
            result = await self._ingest(source, raw, redactor, fp, doc_id, sha, existing, force, actor)
        except (ParseError, UnsupportedFormat, ValidationFailed) as exc:
            result = await self._record_failure(
                source, raw, existing, doc_id, sha, fp, exc, redactor, permanent=True, actor=actor
            )
        except DependencyUnavailable as exc:
            result = await self._record_failure(
                source,
                raw,
                existing,
                doc_id,
                sha,
                fp,
                exc,
                redactor,
                permanent=False,
                infrastructure=True,
                actor=actor,
            )
        except Exception as exc:
            log.exception("ingest failed", extra={"external_ref": raw.external_ref})
            result = await self._record_failure(
                source, raw, existing, doc_id, sha, fp, exc, redactor, permanent=False, actor=actor
            )
        INGEST_DOCS.labels(result.outcome.value).inc()
        INGEST_SECONDS.observe(time.monotonic() - started)
        for kind, n in result.redactions.items():
            REDACTIONS.labels(kind).inc(n)
        return result

    async def _ingest(
        self,
        source: Source,
        raw: RawDocument,
        redactor: Redactor,
        fp: str,
        doc_id: Any,
        sha: str,
        existing: DocumentRecord | None,
        force: bool,
        actor: str,
    ) -> IngestResult:
        acl, acl_from_default = self.effective_acl(source, raw)
        declared_sensitivity = max(source.sensitivity, raw.sensitivity or 0)

        # a document held only for lack of an ACL is picked up again as soon as one exists
        waiting_for_acl = bool(
            existing
            and existing.status is DocStatus.QUARANTINED
            and (existing.quarantine_reason or "").startswith("no_acl_groups")
            and acl
        )

        # 1. unchanged since the last successful run: at most refresh ACLs / revision
        if (
            existing
            and not force
            and not waiting_for_acl
            and existing.content_sha == sha
            and existing.pipeline_fingerprint == fp
        ):
            if existing.status is DocStatus.DEAD:
                return IngestResult(Outcome.DEAD, raw.external_ref, doc_id, reason=existing.last_error)
            if existing.status in (DocStatus.INDEXED, DocStatus.QUARANTINED) and (
                acl or existing.status is DocStatus.QUARANTINED
            ):
                return await self._refresh(
                    source, raw, existing, acl, acl_from_default, declared_sensitivity, actor
                )

        if len(raw.content) > self._s.max_document_bytes:
            raise ValidationFailed(
                f"document is {len(raw.content)} bytes (limit {self._s.max_document_bytes})"
            )

        # 2. parse (CPU-bound for PDF/DOCX: keep the event loop free)
        parsed = await asyncio.to_thread(parse_document, raw)

        # 3. redact everything that can reach the index, before anything is stored or embedded
        findings = RedactionResult(text="")
        clean, title, url = await asyncio.to_thread(self._redact_document, parsed, raw, redactor, findings)
        redactions = dict(findings.findings)

        # 4. quarantine: fail closed. Nothing is indexed, and whatever was indexed before is removed.
        reason = None
        if not acl:
            reason = "no_acl_groups: neither the connector nor the source provides access groups"
        else:
            reason = findings.quarantine_reason(self._s.quarantine_high_findings)
            # an admin reviewed this exact content and released it (never for key material)
            if (
                reason
                and reason != "private_key_material"
                and existing
                and existing.metadata.get("released_sha") == sha
            ):
                reason = None
        if reason:
            await self._store.delete_document(source.product_id, doc_id)
            return await self._quarantine(
                source,
                raw,
                existing,
                doc_id,
                sha,
                fp,
                reason,
                acl,
                acl_from_default,
                declared_sensitivity,
                redactions,
                actor,
            )

        # 5. archive the raw source file (content-addressed). Quarantined documents are never archived.
        if self._objects is not None:
            await self._objects.put(raw_key(source.product_id, sha), raw.content)

        # 6. chunk + enrich
        sensitivity = max(declared_sensitivity, findings.detected_sensitivity)
        drafts = await asyncio.to_thread(self._chunk, clean, raw, title)
        if len(drafts) > MAX_CHUNKS_PER_DOCUMENT:
            raise ValidationFailed(
                f"document produces {len(drafts)} chunks (limit {MAX_CHUNKS_PER_DOCUMENT})"
            )
        chunks = self._build_chunks(
            source, raw, clean, drafts, doc_id, title, url, acl, sensitivity, findings, redactor
        )

        # 7. embed + index, then supersede whatever the previous version left behind
        version = hashlib.sha256(f"{sha}:{fp}".encode()).hexdigest()[:16]
        embedded = await self._embed(chunks, redactor.version, version)
        if embedded:
            await self._store.upsert(embedded)
        await self._store.delete_stale(source.product_id, doc_id, version)

        # 8. record
        attempts_reset = DocumentRecord(
            document_id=doc_id,
            product_id=source.product_id,
            source_id=source.source_id,
            external_ref=raw.external_ref,
            doc_type=raw.doc_type,
            title=title,
            url=url,
            content_sha=sha,
            source_revision=raw.revision,
            version=raw.version,
            acl_groups=acl,
            sensitivity=sensitivity,
            status=DocStatus.INDEXED,
            pipeline_fingerprint=fp,
            chunk_count=len(embedded),
            embed_model=self._embedder.model,
            embed_version=self._embedder.version,
            redaction_version=redactor.version,
            attempts=0,
            last_error=None,
            metadata={
                "format": raw.format.value,
                "acl_from_default": acl_from_default,
                "declared_sensitivity": declared_sensitivity,
                "detected_sensitivity": findings.detected_sensitivity,
                "redactions": redactions,
            },
            indexed_at=utcnow(),
        )
        await self._repo.save_document(attempts_reset)
        INGEST_CHUNKS.inc(len(embedded))
        self._audit.emit(
            Event(
                AuditEvent.DOCUMENT_INDEXED,
                source.product_id,
                actor,
                str(doc_id),
                {"ref": raw.external_ref, "chunks": len(embedded), "redactions": sum(redactions.values())},
            )
        )
        return IngestResult(
            Outcome.INDEXED, raw.external_ref, doc_id, chunks=len(embedded), redactions=redactions
        )

    # ------------------------------------------------------------------ steps

    def _redact_document(
        self, parsed: ParsedDocument, raw: RawDocument, redactor: Redactor, findings: RedactionResult
    ) -> tuple[ParsedDocument, str | None, str | None]:
        blocks: list[Block] = []
        for b in parsed.blocks:
            r = redactor.redact(b.text)
            findings.merge(r)
            blocks.append(b.model_copy(update={"text": r.text}))
        # a private key split across blocks (PDF lines) is only visible in the joined text
        if not findings.critical and any("PRIVATE KEY" in b.text.upper() for b in parsed.blocks):
            joined = redactor.redact("\n".join(b.text for b in parsed.blocks))
            if joined.critical:
                findings.merge(joined)
        title = redactor.redact_text(parsed.title or raw.title or raw.external_ref)
        url = redactor.redact_text(raw.url) if raw.url else None
        meta = dict(parsed.metadata)
        if "payload" in meta:
            meta["payload"] = redactor.redact_json(meta["payload"], findings)
        return parsed.model_copy(update={"blocks": blocks, "title": title, "metadata": meta}), title, url

    def _chunk(self, parsed: ParsedDocument, raw: RawDocument, title: str | None) -> list[ChunkDraft]:
        return chunker_for(raw.format, self._chunk_cfg, self._counter).chunk(parsed, title=title)

    def _build_chunks(
        self,
        source: Source,
        raw: RawDocument,
        parsed: ParsedDocument,
        drafts: list[ChunkDraft],
        doc_id: Any,
        title: str | None,
        url: str | None,
        acl: list[str],
        sensitivity: int,
        findings: RedactionResult,
        redactor: Redactor,
    ) -> list[Chunk]:
        meta = parsed.metadata
        components = _clean_ids([*raw.component_ids, *_as_list(meta.get("component_ids"))])
        entities = _clean_ids([*raw.entity_ids, *_as_list(meta.get("entity_ids"))])
        payload: dict[str, Any] = dict(meta.get("payload") or {})
        payload.update(redactor.redact_json(raw.extra))
        chunks: list[Chunk] = []
        for draft in drafts:
            content = draft.content.strip()
            if not content:
                continue
            ordinal = len(chunks)
            chunks.append(
                Chunk(
                    chunk_id=ids.chunk_id(doc_id, ordinal),
                    product_id=source.product_id,
                    source_id=source.source_id,
                    document_id=doc_id,
                    ordinal=ordinal,
                    doc_type=raw.doc_type,
                    content=content,
                    heading_path=redactor.redact_text(draft.heading_path),
                    token_count=self._counter.count(content),
                    component_ids=components,
                    entity_ids=entities,
                    acl_groups=acl,
                    sensitivity=sensitivity,
                    title=title,
                    url=url,
                    version=raw.version,
                    external_ref=raw.external_ref,
                    updated_at=raw.updated_at,
                    extra={**payload, **draft.extra},
                )
            )
        return chunks

    async def _embed(
        self, chunks: list[Chunk], redaction_version: str, doc_version: str
    ) -> list[EmbeddedChunk]:
        if not chunks:
            return []
        vectors = await self._embedder.embed([c.embed_text for c in chunks], priority=Priority.INGEST)
        out: list[EmbeddedChunk] = []
        for c, vec in zip(chunks, vectors, strict=True):
            idx, vals = encode_document(c.embed_text)
            out.append(
                EmbeddedChunk(
                    chunk=c,
                    dense=vec,
                    sparse_indices=idx,
                    sparse_values=vals,
                    embed_model=self._embedder.model,
                    embed_version=self._embedder.version,
                    redaction_version=redaction_version,
                    document_version=doc_version,
                )
            )
        return out

    # ------------------------------------------------------------------ non-index outcomes

    async def _refresh(
        self,
        source: Source,
        raw: RawDocument,
        existing: DocumentRecord,
        acl: list[str],
        acl_from_default: bool,
        declared_sensitivity: int,
        actor: str,
    ) -> IngestResult:
        detected = int(existing.metadata.get("detected_sensitivity", 1))
        sensitivity = max(declared_sensitivity, detected)
        changed = acl != existing.acl_groups or sensitivity != existing.sensitivity
        update: dict[str, Any] = {"source_revision": raw.revision, "version": raw.version}
        if changed and existing.status is DocStatus.INDEXED:
            await self._store.set_acl(source.product_id, existing.document_id, acl, sensitivity)
            update.update(
                acl_groups=acl,
                sensitivity=sensitivity,
                metadata={**existing.metadata, "acl_from_default": acl_from_default},
            )
            await self._repo.save_document(existing.model_copy(update=update))
            self._audit.emit(
                Event(
                    AuditEvent.DOCUMENT_ACL_CHANGED,
                    source.product_id,
                    actor,
                    str(existing.document_id),
                    {"ref": raw.external_ref, "groups": acl, "sensitivity": sensitivity},
                )
            )
            return IngestResult(
                Outcome.ACL_UPDATED, raw.external_ref, existing.document_id, chunks=existing.chunk_count
            )
        if existing.source_revision != raw.revision or existing.version != raw.version:
            await self._repo.save_document(existing.model_copy(update=update))
        return IngestResult(
            Outcome.UNCHANGED, raw.external_ref, existing.document_id, chunks=existing.chunk_count
        )

    async def _quarantine(
        self,
        source: Source,
        raw: RawDocument,
        existing: DocumentRecord | None,
        doc_id: Any,
        sha: str,
        fp: str,
        reason: str,
        acl: list[str],
        acl_from_default: bool,
        sensitivity: int,
        redactions: dict[str, int],
        actor: str,
    ) -> IngestResult:
        rec = DocumentRecord(
            document_id=doc_id,
            product_id=source.product_id,
            source_id=source.source_id,
            external_ref=raw.external_ref,
            doc_type=raw.doc_type,
            title=None,  # nothing from a quarantined document is shown anywhere
            content_sha=sha,
            source_revision=raw.revision,
            version=raw.version,
            acl_groups=acl,
            sensitivity=max(sensitivity, 2),
            status=DocStatus.QUARANTINED,
            quarantine_reason=reason,
            pipeline_fingerprint=fp,
            chunk_count=0,
            attempts=0,
            metadata={
                "format": raw.format.value,
                "acl_from_default": acl_from_default,
                "redactions": redactions,
            },
        )
        await self._repo.save_document(rec)
        self._audit.emit(
            Event(
                AuditEvent.DOCUMENT_QUARANTINED,
                source.product_id,
                actor,
                str(doc_id),
                {"ref": raw.external_ref, "reason": reason},
            )
        )
        return IngestResult(
            Outcome.QUARANTINED, raw.external_ref, doc_id, reason=reason, redactions=redactions
        )

    async def _record_failure(
        self,
        source: Source,
        raw: RawDocument,
        existing: DocumentRecord | None,
        doc_id: Any,
        sha: str,
        fp: str,
        exc: Exception,
        redactor: Redactor,
        *,
        permanent: bool,
        infrastructure: bool = False,
        actor: str,
    ) -> IngestResult:
        reason = redactor.redact_text(f"{type(exc).__name__}: {exc}")[:500]
        prior = existing.attempts if existing else 0
        # Infrastructure outages are not the document's fault: they do not use up its retries.
        attempts = prior if infrastructure else prior + 1
        dead = permanent or attempts >= self._s.max_attempts
        base = existing.model_dump() if existing else {}
        base.update(
            document_id=doc_id,
            product_id=source.product_id,
            source_id=source.source_id,
            external_ref=raw.external_ref,
            doc_type=raw.doc_type,
            content_sha=sha,
            source_revision=raw.revision,
            version=raw.version,
            acl_groups=base.get("acl_groups") or sorted(set(raw.acl_groups or source.default_acl_groups)),
            status=DocStatus.DEAD if dead else DocStatus.FAILED,
            pipeline_fingerprint=fp,
            attempts=attempts,
            last_error=reason,
        )
        try:
            await self._repo.save_document(DocumentRecord.model_validate(base))
        except Exception:
            log.warning("could not record failure", extra={"external_ref": raw.external_ref})
        if dead:
            self._audit.emit(
                Event(
                    AuditEvent.DOCUMENT_DEAD,
                    source.product_id,
                    actor,
                    str(doc_id),
                    {"ref": raw.external_ref, "reason": reason},
                )
            )
        return IngestResult(
            Outcome.DEAD if dead else Outcome.FAILED,
            raw.external_ref,
            doc_id,
            reason=reason,
            infrastructure_failure=infrastructure,
        )

    # ------------------------------------------------------------------ deletion and ACLs

    async def delete_document(self, product_id: Any, document_id: Any, *, actor: str = "system") -> bool:
        rec = await self._repo.get_document(product_id, document_id)
        if rec is None or rec.status is DocStatus.DELETED:
            return False
        await self._store.delete_document(product_id, document_id)
        await self._repo.save_document(
            rec.model_copy(update={"status": DocStatus.DELETED, "chunk_count": 0, "deleted_at": utcnow()})
        )
        self._audit.emit(
            Event(AuditEvent.DOCUMENT_DELETED, product_id, actor, str(document_id), {"ref": rec.external_ref})
        )
        INGEST_DOCS.labels(Outcome.DELETED.value).inc()
        return True

    async def release_quarantine(self, product_id: Any, document_id: Any, *, actor: str) -> bool:
        """Mark a reviewed quarantined document for indexing at the next sync of its source.

        The content is still redacted; only the "too many secrets" hold is lifted, for this exact
        content hash. Private key material can never be released: remove it from the source."""
        rec = await self._repo.get_document(product_id, document_id)
        if rec is None or rec.status is not DocStatus.QUARANTINED or not rec.content_sha:
            return False
        if rec.quarantine_reason == "private_key_material":
            raise ValidationFailed(
                "a document containing private key material cannot be released; remove the key at the source"
            )
        await self._repo.save_document(
            rec.model_copy(
                update={
                    "metadata": {**rec.metadata, "released_sha": rec.content_sha, "released_by": actor},
                    "pipeline_fingerprint": None,  # forces re-processing on the next sync
                }
            )
        )
        return True

    async def reapply_source_defaults(self, source: Source, *, actor: str = "system") -> int:
        """After a source's default ACL/sensitivity changes, re-scope documents that inherited it."""
        n = 0
        for rec in (await self._repo.documents_by_ref(source.product_id, source.source_id)).values():
            if rec.status is not DocStatus.INDEXED or not rec.metadata.get("acl_from_default"):
                continue
            sensitivity = max(source.sensitivity, int(rec.metadata.get("detected_sensitivity", 1)))
            acl = sorted(set(source.default_acl_groups))
            if not acl:
                # defaults removed entirely: fail closed by taking the document out of the index
                await self._store.delete_document(source.product_id, rec.document_id)
                await self._repo.save_document(
                    rec.model_copy(
                        update={
                            "status": DocStatus.QUARANTINED,
                            "quarantine_reason": "no_acl_groups: source default removed",
                            "chunk_count": 0,
                        }
                    )
                )
                n += 1
                continue
            if acl != rec.acl_groups or sensitivity != rec.sensitivity:
                await self._store.set_acl(source.product_id, rec.document_id, acl, sensitivity)
                await self._repo.save_document(
                    rec.model_copy(update={"acl_groups": acl, "sensitivity": sensitivity})
                )
                self._audit.emit(
                    Event(
                        AuditEvent.DOCUMENT_ACL_CHANGED,
                        source.product_id,
                        actor,
                        str(rec.document_id),
                        {"ref": rec.external_ref, "groups": acl},
                    )
                )
                n += 1
        return n


def _as_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(v) for v in value if isinstance(v, str | int)]
    return []


def _clean_ids(values: list[str]) -> list[str]:
    out: list[str] = []
    for v in values:
        v = v.strip()[:_MAX_ID_LEN]
        if v and v not in out:
            out.append(v)
        if len(out) >= _MAX_IDS:
            break
    return out
