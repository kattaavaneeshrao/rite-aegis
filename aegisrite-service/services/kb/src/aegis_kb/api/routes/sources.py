"""Knowledge sources and sync runs."""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse

from aegis_kb.api.auth import reader, require_product
from aegis_kb.api.deps import check_if_match, get_services, load_source, set_etag, source_changed
from aegis_kb.api.idempotency import fingerprint, run_idempotent
from aegis_kb.api.schemas import (
    RetryOut,
    RunOut,
    SourceCreate,
    SourceOut,
    SourceUpdate,
    StatsOut,
    SyncRequest,
)
from aegis_kb.api.validators import validate_source
from aegis_kb.audit import AuditEvent, Event
from aegis_kb.db.repo import DocumentQuery
from aegis_kb.domain import CallerContext, DocStatus, RunStatus, Source, SourceKind, SyncRun
from aegis_kb.errors import Conflict, NotFound, ValidationFailed
from aegis_kb.services import Services

router = APIRouter(prefix="/api/v1/products/{product_id}", tags=["sources"])

PULL_KINDS = {SourceKind.FILESYSTEM, SourceKind.GIT}


@router.post("/knowledge-sources", status_code=201, response_model=SourceOut)
async def create_source(
    product_id: uuid.UUID,
    body: SourceCreate,
    response: Response,
    caller: CallerContext = Depends(reader("kb.write")),
    svc: Services = Depends(get_services),
) -> SourceOut:
    require_product(caller, product_id)
    source = Source(
        product_id=product_id,
        name=body.name,
        kind=body.kind,
        config=body.config,
        default_acl_groups=body.default_acl_groups,
        sensitivity=body.sensitivity,
    )
    validate_source(source, svc.settings)
    await svc.repo.create_source(source)
    svc.audit.emit(
        Event(
            AuditEvent.SOURCE_CREATED,
            product_id,
            caller.subject,
            str(source.source_id),
            {"name": source.name, "kind": source.kind.value},
        )
    )
    set_etag(response, source)
    return SourceOut.of(source)


@router.get("/knowledge-sources", response_model=list[SourceOut])
async def list_sources(
    product_id: uuid.UUID,
    caller: CallerContext = Depends(reader("kb.read")),
    svc: Services = Depends(get_services),
) -> list[SourceOut]:
    require_product(caller, product_id)
    return [SourceOut.of(s) for s in await svc.repo.list_sources(product_id)]


@router.get("/knowledge-sources/{source_id}", response_model=SourceOut)
async def get_source(
    product_id: uuid.UUID,
    source_id: uuid.UUID,
    response: Response,
    caller: CallerContext = Depends(reader("kb.read")),
    svc: Services = Depends(get_services),
) -> SourceOut:
    require_product(caller, product_id)
    source = await load_source(svc, product_id, source_id)
    counts = await svc.repo.status_counts(product_id, source_id)
    set_etag(response, source)
    return SourceOut.of(source, counts.by_status)


@router.patch("/knowledge-sources/{source_id}", response_model=SourceOut)
async def update_source(
    request: Request,
    product_id: uuid.UUID,
    source_id: uuid.UUID,
    body: SourceUpdate,
    response: Response,
    caller: CallerContext = Depends(reader("kb.write")),
    svc: Services = Depends(get_services),
) -> SourceOut:
    require_product(caller, product_id)
    source = await load_source(svc, product_id, source_id)
    check_if_match(request, source)
    read_version = source.updated_at
    scope_changed = False
    if body.name is not None:
        source.name = body.name
    if body.config is not None:
        source.config = body.config
    if body.default_acl_groups is not None:
        groups = sorted({g.strip() for g in body.default_acl_groups if g.strip()})
        scope_changed |= groups != source.default_acl_groups
        source.default_acl_groups = groups
    if body.sensitivity is not None:
        scope_changed |= body.sensitivity != source.sensitivity
        source.sensitivity = body.sensitivity
    if body.paused is not None:
        source.paused = body.paused
    validate_source(source, svc.settings)
    # saved only if nobody wrote the source since it was read: two edits sent with the same ETag cannot both win
    if not await svc.repo.save_source(source, expected_updated_at=read_version):
        raise source_changed()
    if scope_changed:  # documents that inherited the old default move to the new one right away
        await svc.pipeline.reapply_source_defaults(source, actor=caller.subject)
    svc.audit.emit(
        Event(
            AuditEvent.SOURCE_UPDATED,
            product_id,
            caller.subject,
            str(source_id),
            body.model_dump(exclude_none=True, exclude={"config"}),
        )
    )
    fresh = await load_source(svc, product_id, source_id)
    set_etag(response, fresh)
    return SourceOut.of(fresh)


@router.delete("/knowledge-sources/{source_id}", status_code=204)
async def delete_source(
    request: Request,
    product_id: uuid.UUID,
    source_id: uuid.UUID,
    caller: CallerContext = Depends(reader("kb.write")),
    svc: Services = Depends(get_services),
) -> Response:
    require_product(caller, product_id)
    source = await load_source(svc, product_id, source_id)
    check_if_match(request, source)
    for run in await svc.repo.list_runs(product_id, source_id, limit=50):
        if run.status in (RunStatus.QUEUED, RunStatus.RUNNING):
            await svc.repo.cancel_run(product_id, run.run_id)
    cursor = None
    while True:
        page = await svc.repo.list_documents(
            product_id, DocumentQuery(source_id=source_id, limit=200, cursor=cursor)
        )
        for d in page.items:
            await svc.pipeline.delete_document(product_id, d.document_id, actor=caller.subject)
        if not page.next_cursor:
            break
        cursor = page.next_cursor
    await svc.repo.delete_source(product_id, source_id)
    svc.audit.emit(
        Event(AuditEvent.SOURCE_DELETED, product_id, caller.subject, str(source_id), {"name": source.name})
    )
    return Response(status_code=204)


# ------------------------------------------------------------------------------- sync runs


@router.post("/knowledge-sources/{source_id}:sync", status_code=202, response_model=RunOut)
async def request_sync(
    request: Request,
    product_id: uuid.UUID,
    source_id: uuid.UUID,
    body: SyncRequest | None = None,
    caller: CallerContext = Depends(reader("kb.write")),
    svc: Services = Depends(get_services),
) -> Response:
    require_product(caller, product_id)
    body = body or SyncRequest()
    source = await load_source(svc, product_id, source_id)
    if source.kind not in PULL_KINDS:
        raise ValidationFailed(
            f"a {source.kind.value} source has nothing to pull: push documents to it instead"
        )
    if source.paused:
        raise Conflict("the source is paused; resume it before syncing")

    async def handler() -> tuple[int, dict[str, Any]]:
        run, created = await svc.repo.enqueue_run(
            SyncRun(
                product_id=product_id,
                source_id=source_id,
                trigger="api",
                requested_by=caller.subject,
                full_resync=body.full,
            )
        )
        svc.audit.emit(
            Event(
                AuditEvent.SYNC_REQUESTED,
                product_id,
                caller.subject,
                str(source_id),
                {"run_id": str(run.run_id), "full": body.full, "coalesced": not created},
            )
        )
        return 202, RunOut.of(run, coalesced=not created).model_dump(mode="json")

    status, payload, replayed = await run_idempotent(
        request, svc.repo, caller, fingerprint(str(source_id), body.model_dump()), handler
    )
    headers = {"Idempotent-Replayed": "true"} if replayed else {}
    return JSONResponse(payload, status_code=status, headers=headers)


@router.get("/knowledge-sources/{source_id}/sync-runs", response_model=list[RunOut])
async def list_runs(
    product_id: uuid.UUID,
    source_id: uuid.UUID,
    limit: int = 20,
    caller: CallerContext = Depends(reader("kb.read")),
    svc: Services = Depends(get_services),
) -> list[RunOut]:
    require_product(caller, product_id)
    await load_source(svc, product_id, source_id)
    return [RunOut.of(r) for r in await svc.repo.list_runs(product_id, source_id, max(1, min(limit, 100)))]


@router.get("/sync-runs/{run_id}", response_model=RunOut)
async def get_run(
    product_id: uuid.UUID,
    run_id: uuid.UUID,
    caller: CallerContext = Depends(reader("kb.read")),
    svc: Services = Depends(get_services),
) -> RunOut:
    require_product(caller, product_id)
    run = await svc.repo.get_run(product_id, run_id)
    if run is None:
        raise NotFound("sync run not found")
    return RunOut.of(run)


@router.post("/sync-runs/{run_id}:cancel", response_model=RunOut)
async def cancel_run(
    product_id: uuid.UUID,
    run_id: uuid.UUID,
    caller: CallerContext = Depends(reader("kb.write")),
    svc: Services = Depends(get_services),
) -> RunOut:
    require_product(caller, product_id)
    if not await svc.repo.cancel_run(product_id, run_id):
        raise Conflict("the run is not queued or running")
    run = await svc.repo.get_run(product_id, run_id)
    if run is None:
        raise RuntimeError("the sync run could not be read back")
    return RunOut.of(run)


@router.post("/knowledge-sources/{source_id}/dead-letters:retry", response_model=RetryOut)
async def retry_dead_letters(
    product_id: uuid.UUID,
    source_id: uuid.UUID,
    caller: CallerContext = Depends(reader("kb.admin")),
    svc: Services = Depends(get_services),
) -> RetryOut:
    """Give failed and dead documents a fresh retry budget; the next sync picks them up (admin)."""
    require_product(caller, product_id)
    await load_source(svc, product_id, source_id)
    stuck = []
    for status in (
        DocStatus.DEAD,
        DocStatus.FAILED,
    ):  # collect first: resetting moves dead documents into "failed"
        cursor = None
        while True:
            page = await svc.repo.list_documents(
                product_id, DocumentQuery(source_id=source_id, status=status, limit=200, cursor=cursor)
            )
            stuck.extend(page.items)
            if not page.next_cursor:
                break
            cursor = page.next_cursor
    for d in stuck:
        await svc.repo.save_document(
            d.model_copy(update={"status": DocStatus.FAILED, "attempts": 0, "pipeline_fingerprint": None})
        )
    return RetryOut(reset=len(stuck))


@router.get("/knowledge/stats", response_model=StatsOut)
async def stats(
    product_id: uuid.UUID,
    caller: CallerContext = Depends(reader("kb.read")),
    svc: Services = Depends(get_services),
) -> StatsOut:
    require_product(caller, product_id)
    return StatsOut(
        sources=len(await svc.repo.list_sources(product_id)),
        documents=(await svc.repo.status_counts(product_id)).by_status,
        vectors=await svc.store.count(product_id),
        embed_model=svc.embedder.model,
        vector_generation=svc.store.generation,
    )
