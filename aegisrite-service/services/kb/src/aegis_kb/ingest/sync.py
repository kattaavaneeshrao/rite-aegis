"""Source synchronisation: list, skip the unchanged, ingest the rest, tombstone the vanished.

This is the unit of work a Temporal activity will wrap later (TRD 7.1 "Knowledge source sync"):
it is idempotent, reports progress through a heartbeat callback, and stops promptly when the
heartbeat says the run was cancelled.
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from aegis_kb.config import Settings
from aegis_kb.db.repo import MetadataRepo
from aegis_kb.domain import DocStatus, DocumentRecord, DocumentRef, Source
from aegis_kb.errors import AegisError, ConnectorError, NotFound
from aegis_kb.ingest.pipeline import IngestPipeline, IngestResult, Outcome
from aegis_kb.sources import KnowledgeConnector

log = logging.getLogger(__name__)

Heartbeat = Callable[[dict[str, int]], Awaitable[bool]]
_INFRA_ABORT_AFTER = 3
_MASS_DELETE_MIN_DOCS = 10
_MASS_DELETE_FRACTION = 0.5


class SyncCancelled(Exception):
    pass


class SyncAborted(Exception):
    """The sync stopped for a reason retrying later may fix (model server down, connector failure)."""


@dataclass
class SyncReport:
    counters: Counter[str] = field(default_factory=Counter)
    failures: list[str] = field(default_factory=list)  # at most 20 "ref: reason" lines
    skipped_locked: bool = False


async def sync_source(
    pipeline: IngestPipeline,
    repo: MetadataRepo,
    settings: Settings,
    source: Source,
    connector: KnowledgeConnector,
    *,
    full: bool = False,
    heartbeat: Heartbeat | None = None,
    actor: str = "system",
) -> SyncReport:
    report = SyncReport()
    async with repo.source_lock(source.source_id) as acquired:
        if not acquired:
            report.skipped_locked = True
            return report
        await _run(pipeline, repo, settings, source, connector, full, heartbeat, actor, report)
    return report


async def _run(
    pipeline: IngestPipeline,
    repo: MetadataRepo,
    settings: Settings,
    source: Source,
    connector: KnowledgeConnector,
    full: bool,
    heartbeat: Heartbeat | None,
    actor: str,
    report: SyncReport,
) -> None:
    c = report.counters
    redactor = pipeline.redactor_for(source)
    fp = pipeline.fingerprint(redactor)
    known = await repo.documents_by_ref(source.product_id, source.source_id)

    try:
        listing = await connector.list_documents(None if full else source.cursor)
    except AegisError as exc:
        raise SyncAborted(f"listing failed: {exc.detail}") from exc
    c["listed"] = len(listing.refs)

    if listing.complete:
        _guard_mass_delete(source, known, {r.external_ref for r in listing.refs}, listing.refs)

    sem = asyncio.Semaphore(settings.sync_concurrency)
    infra_failures = 0
    cancelled = False
    last_beat = 0.0
    loop = asyncio.get_running_loop()

    async def handle(ref: DocumentRef) -> IngestResult | None:
        nonlocal infra_failures
        if infra_failures >= _INFRA_ABORT_AFTER or cancelled:
            return None
        prior = known.get(ref.external_ref)
        # cheap skip: the source says nothing changed, so do not even fetch (TRD: cursor + content hash)
        if (
            not full
            and prior is not None
            and ref.revision is not None
            and prior.source_revision == ref.revision
            and prior.pipeline_fingerprint == fp
            and prior.status in (DocStatus.INDEXED, DocStatus.QUARANTINED, DocStatus.DEAD)
            and not _needs_acl_pickup(prior, source)
        ):
            c["skipped_unchanged"] += 1
            return None
        async with sem:
            if infra_failures >= _INFRA_ABORT_AFTER or cancelled:
                return None
            try:
                raw = await connector.fetch(ref)
            except NotFound:
                c["vanished"] += 1
                return None
            except AegisError as exc:
                c["failed"] += 1
                _note(report, ref.external_ref, exc.detail)
                return None
            result = await pipeline.ingest(source, raw, force=full, actor=actor)
        c[result.outcome.value] += 1
        c["chunks"] += result.chunks if result.outcome is Outcome.INDEXED else 0
        if result.infrastructure_failure:
            infra_failures += 1
        else:
            infra_failures = 0
        if result.outcome in (Outcome.FAILED, Outcome.DEAD) and result.reason:
            _note(report, result.external_ref, result.reason)
        return result

    refs = listing.refs
    batch = max(1, settings.sync_concurrency * 4)
    for i in range(0, len(refs), batch):
        await asyncio.gather(*(handle(r) for r in refs[i : i + batch]))
        if infra_failures >= _INFRA_ABORT_AFTER:
            raise SyncAborted(
                "the embedding, vector or database service is failing; the sync will be retried"
            )
        if heartbeat is not None and (loop.time() - last_beat >= 1.0 or i + batch >= len(refs)):
            last_beat = loop.time()
            if not await heartbeat(dict(c)):
                cancelled = True
                raise SyncCancelled()

    # tombstones: documents that vanished from a complete listing, plus explicit deletions
    gone = set(listing.deleted)
    if listing.complete:
        present = {r.external_ref for r in listing.refs}
        gone |= {ref for ref in known if ref not in present}
    for ref in sorted(gone):
        rec = known.get(ref)
        if rec is not None and await pipeline.delete_document(
            source.product_id, rec.document_id, actor=actor
        ):
            c["deleted"] += 1

    # only the sync's own bookkeeping: `source` is the copy read when the run started, and writing it back
    # would revert any edit made since (paused, ACL, sensitivity, config)
    await repo.record_sync(source.product_id, source.source_id, listing.cursor)
    if heartbeat is not None:
        await heartbeat(dict(c))


def _needs_acl_pickup(prior: DocumentRecord, source: Source) -> bool:
    """Revision unchanged but the source now has the ACL the document was waiting for."""
    return (
        prior.status is DocStatus.QUARANTINED
        and (prior.quarantine_reason or "").startswith("no_acl_groups")
        and bool(source.default_acl_groups)
    )


def _guard_mass_delete(
    source: Source, known: dict[str, DocumentRecord], present: set[str], refs: list[DocumentRef]
) -> None:
    """An empty or drastically smaller "complete" listing is far more likely a broken mount or an
    expired token than a real mass deletion: refuse rather than wipe the index."""
    live = [r for r, d in known.items() if d.status is not DocStatus.DELETED]
    vanished = [r for r in live if r not in present]
    if source.config.get("allow_mass_delete"):
        return
    if not refs and live:
        raise ConnectorError(
            f"the source listed no documents but {len(live)} are indexed; refusing to delete them "
            "(set allow_mass_delete on the source if this is intended)"
        )
    if len(live) >= _MASS_DELETE_MIN_DOCS and len(vanished) > len(live) * _MASS_DELETE_FRACTION:
        raise ConnectorError(
            f"{len(vanished)} of {len(live)} indexed documents vanished from the source; refusing to delete them "
            "(set allow_mass_delete on the source if this is intended)"
        )


def _note(report: SyncReport, ref: str, reason: str) -> None:
    if len(report.failures) < 20:
        report.failures.append(f"{ref}: {reason[:200]}")
