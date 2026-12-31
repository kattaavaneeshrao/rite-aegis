"""Documents: upload, push records, list, delete, release from quarantine."""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, File, Form, Request, Response, UploadFile
from fastapi.responses import JSONResponse

from aegis_kb.api.auth import reader, require_product
from aegis_kb.api.deps import csv, get_services
from aegis_kb.api.idempotency import fingerprint, run_idempotent
from aegis_kb.api.schemas import (
    DocumentOut,
    DocumentPageOut,
    IngestResultOut,
    RecordsIn,
    RecordsOut,
    ReleaseOut,
)
from aegis_kb.db.repo import DocumentQuery
from aegis_kb.domain import (
    CallerContext,
    DocStatus,
    DocType,
    RawDocument,
    Source,
    SourceKind,
)
from aegis_kb.errors import NotFound, PayloadTooLarge, UnsupportedFormat, ValidationFailed
from aegis_kb.ingest import IngestResult, Outcome
from aegis_kb.parsing import detect_format
from aegis_kb.services import Services
from aegis_kb.sources import RECORD_KINDS, record_to_raw

router = APIRouter(prefix="/api/v1/products/{product_id}/knowledge", tags=["documents"])

_READ_CHUNK = 1024 * 1024


async def _read_limited(file: UploadFile, limit: int) -> bytes:
    data = bytearray()
    while chunk := await file.read(_READ_CHUNK):
        data += chunk
        if len(data) > limit:
            raise PayloadTooLarge(f"files are limited to {limit} bytes")
    return bytes(data)


async def _managed_source(
    svc: Services, product_id: uuid.UUID, name: str, kind: SourceKind, acl: list[str], sensitivity: int
) -> Source:
    """Upload and record sources are created on first use; their ACL comes from each request."""
    for s in await svc.repo.list_sources(product_id):
        if s.name == name and s.kind is kind:
            return s
    source = Source(
        product_id=product_id, name=name, kind=kind, default_acl_groups=acl, sensitivity=sensitivity
    )
    try:
        await svc.repo.create_source(source)
    except Exception:
        for s in await svc.repo.list_sources(product_id):
            if s.name == name:
                return s
        raise
    return source


def _result(r: IngestResult) -> IngestResultOut:
    return IngestResultOut(
        external_ref=r.external_ref,
        document_id=r.document_id,
        outcome=r.outcome.value,
        chunks=r.chunks,
        reason=r.reason,
    )


@router.post("/documents", status_code=201, response_model=IngestResultOut)
async def upload_document(
    request: Request,
    product_id: uuid.UUID,
    file: UploadFile = File(...),
    acl_groups: str = Form(..., description="comma-separated groups that may see the document"),
    sensitivity: int = Form(1, ge=1, le=3),
    doc_type: DocType = Form(DocType.RUNBOOK),
    title: str | None = Form(None, max_length=300),
    external_ref: str | None = Form(None, max_length=500),
    component_ids: str | None = Form(None),
    entity_ids: str | None = Form(None),
    caller: CallerContext = Depends(reader("kb.write")),
    svc: Services = Depends(get_services),
) -> Response:
    require_product(caller, product_id)
    groups = csv(acl_groups)
    if not groups:
        raise ValidationFailed("acl_groups must name at least one group")
    data = await _read_limited(file, svc.settings.max_document_bytes)
    filename = (file.filename or "upload").replace("\\", "/").rsplit("/", 1)[-1]
    fmt = detect_format(filename, file.content_type, data[:8])
    if fmt is None:
        raise UnsupportedFormat(f"cannot tell what kind of document {filename!r} is")
    ref = (external_ref or filename).strip()
    raw = RawDocument(
        external_ref=ref,
        content=data,
        format=fmt,
        doc_type=doc_type,
        title=title,
        acl_groups=groups,
        sensitivity=sensitivity,
        component_ids=csv(component_ids),
        entity_ids=csv(entity_ids),
    )
    source = await _managed_source(svc, product_id, "uploads", SourceKind.UPLOAD, groups, sensitivity)

    async def handler() -> tuple[int, dict[str, Any]]:
        res = await svc.pipeline.ingest(source, raw, actor=caller.subject)
        _raise_for_failure(res)
        return 201, _result(res).model_dump(mode="json")

    sha = fingerprint(
        data, ref, groups, sensitivity, doc_type.value, title, csv(component_ids), csv(entity_ids)
    )
    status, payload, replayed = await run_idempotent(request, svc.repo, caller, sha, handler)
    return JSONResponse(
        payload, status_code=status, headers={"Idempotent-Replayed": "true"} if replayed else {}
    )


def _raise_for_failure(res: IngestResult) -> None:
    """An upload is a request/response: tell the uploader why it did not work."""
    from aegis_kb.errors import DependencyUnavailable

    if res.outcome is Outcome.DEAD:
        raise ValidationFailed(f"the document was rejected: {res.reason}")
    if res.outcome is Outcome.FAILED:
        raise DependencyUnavailable(f"the document could not be indexed yet: {res.reason}")


@router.post("/records", response_model=RecordsOut)
async def push_records(
    request: Request,
    product_id: uuid.UUID,
    body: RecordsIn,
    caller: CallerContext = Depends(reader("kb.write")),
    svc: Services = Depends(get_services),
) -> Response:
    require_product(caller, product_id)
    if body.kind not in RECORD_KINDS:
        raise ValidationFailed(f"unknown record kind {body.kind!r}; expected one of {sorted(RECORD_KINDS)}")
    kind, _, _, _ = RECORD_KINDS[body.kind]
    groups = sorted({g.strip() for g in body.acl_groups if g.strip()})
    source = await _managed_source(
        svc, product_id, body.kind.replace("_", "-"), kind, groups, body.sensitivity
    )

    async def handler() -> tuple[int, dict[str, Any]]:
        out: list[IngestResultOut] = []
        for rec in body.records:
            try:
                raw = record_to_raw(body.kind, rec).model_copy(
                    update={"acl_groups": groups, "sensitivity": body.sensitivity}
                )
            except ValidationFailed as exc:
                out.append(
                    IngestResultOut(
                        external_ref=str(rec.get("id", "?")),
                        document_id=None,
                        outcome="rejected",
                        reason=exc.detail,
                    )
                )
                continue
            out.append(_result(await svc.pipeline.ingest(source, raw, actor=caller.subject)))
        return 200, RecordsOut(source_id=source.source_id, results=out).model_dump(mode="json")

    sha = fingerprint(body.model_dump())
    status, payload, replayed = await run_idempotent(request, svc.repo, caller, sha, handler)
    return JSONResponse(
        payload, status_code=status, headers={"Idempotent-Replayed": "true"} if replayed else {}
    )


@router.get("/documents", response_model=DocumentPageOut)
async def list_documents(
    product_id: uuid.UUID,
    source_id: uuid.UUID | None = None,
    status: DocStatus | None = None,
    doc_type: DocType | None = None,
    prefix: str | None = None,
    cursor: str | None = None,
    limit: int = 50,
    caller: CallerContext = Depends(reader("kb.read")),
    svc: Services = Depends(get_services),
) -> DocumentPageOut:
    require_product(caller, product_id)
    try:
        page = await svc.repo.list_documents(
            product_id,
            DocumentQuery(
                source_id=source_id,
                status=status,
                doc_type=doc_type,
                external_ref_prefix=prefix,
                cursor=cursor,
                limit=max(1, min(limit, 200)),
            ),
        )
    except ValueError as exc:
        raise ValidationFailed(str(exc)) from exc
    docs = [d for d in page.items if _visible(d, caller)]
    return DocumentPageOut(items=[DocumentOut.of(d) for d in docs], next_cursor=page.next_cursor)


def _visible(d: Any, caller: CallerContext) -> bool:
    """Metadata is scoped like content: an admin sees everything in the product; others see what
    their groups and sensitivity ceiling allow (a quarantined document shows to admins only)."""
    if caller.has_scope("kb.admin"):
        return True
    if d.status is DocStatus.QUARANTINED:
        return False
    return bool(caller.groups.intersection(d.acl_groups)) and d.sensitivity <= caller.max_sensitivity


@router.get("/documents/{document_id}", response_model=DocumentOut)
async def get_document(
    product_id: uuid.UUID,
    document_id: uuid.UUID,
    caller: CallerContext = Depends(reader("kb.read")),
    svc: Services = Depends(get_services),
) -> DocumentOut:
    require_product(caller, product_id)
    d = await svc.repo.get_document(product_id, document_id)
    if d is None or not _visible(d, caller):
        raise NotFound("document not found")
    return DocumentOut.of(d)


@router.delete("/documents/{document_id}", status_code=204)
async def delete_document(
    product_id: uuid.UUID,
    document_id: uuid.UUID,
    caller: CallerContext = Depends(reader("kb.write")),
    svc: Services = Depends(get_services),
) -> Response:
    require_product(caller, product_id)
    if not await svc.pipeline.delete_document(product_id, document_id, actor=caller.subject):
        raise NotFound("document not found")
    return Response(status_code=204)


@router.post("/documents/{document_id}:release", response_model=ReleaseOut)
async def release_quarantine(
    product_id: uuid.UUID,
    document_id: uuid.UUID,
    caller: CallerContext = Depends(reader("kb.admin")),
    svc: Services = Depends(get_services),
) -> ReleaseOut:
    """Admin review: lift the "too many secrets" hold for this exact content (never for key material)."""
    require_product(caller, product_id)
    if not await svc.pipeline.release_quarantine(product_id, document_id, actor=caller.subject):
        raise NotFound("no quarantined document with that id")
    return ReleaseOut(
        document_id=document_id,
        released=True,
        next_step="run a sync of its source, or upload the same content again; it will be indexed redacted",
    )
