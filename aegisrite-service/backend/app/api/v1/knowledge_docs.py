"""An application's knowledge, under Catalog in the console (story A-05): the runbooks and
manuals the agents search, kept in the knowledge base.

Everyone signed in sees the list. An Admin adds a document or removes one, with a recent sign-in
and a reason, audited. Fault documents reach the knowledge base with a pack import and each rule
saved in the Catalog (app.api.v1.catalog). When kb is down the API says so (503 KB_UNAVAILABLE).
"""

import base64
import binascii
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Path, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_db, require_any_role
from app.core.errors import HTTP_422, AppError
from app.knowledge.admin import KnowledgeAdmin, KnowledgeAdminError
from app.models.product import Product
from app.repositories.audit_repo import AuditRepository
from app.schemas.audit import AuditActor
from app.schemas.auth import CurrentUser
from app.schemas.common import APIResponse
from app.schemas.knowledge_docs import (
    KnowledgeDocumentRead,
    KnowledgeRemove,
    KnowledgeUpload,
    KnowledgeUploaded,
)

router = APIRouter(
    prefix="/products/{product}/knowledge",
    tags=["knowledge"],
    dependencies=[Depends(get_current_user)],
)

Session = Annotated[AsyncSession, Depends(get_db)]
FreshAdmin = Annotated[CurrentUser, Depends(require_any_role("Admin", fresh=True))]
ProductKey = Annotated[str, Path(pattern=r"^[A-Za-z][A-Za-z0-9_]{1,31}$")]


def get_knowledge_admin() -> KnowledgeAdmin:
    """kb's document API; tests replace it."""
    return KnowledgeAdmin()


Kb = Annotated[KnowledgeAdmin, Depends(get_knowledge_admin)]


def _unavailable(exc: KnowledgeAdminError) -> AppError:
    return AppError(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE, code="KB_UNAVAILABLE", message=str(exc)
    )


async def _product(session: AsyncSession, key: str) -> Product:
    found = await session.scalar(select(Product).where(Product.key == key.upper()))
    if found is None:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="PRODUCT_NOT_FOUND",
            message=f"{key.upper()} is not in the product registry",
        )
    return found


@router.get("/documents", response_model=APIResponse[list[KnowledgeDocumentRead]])
async def list_documents(
    product: ProductKey, session: Session, kb: Kb
) -> APIResponse[list[KnowledgeDocumentRead]]:
    """The application's documents in the knowledge base: runbooks, manuals, fault documents
    and the rest, with whether each is indexed."""
    found = await _product(session, product)
    try:
        items = await kb.documents(found.id)
    except KnowledgeAdminError as exc:
        raise _unavailable(exc) from exc
    return APIResponse(
        success=True, data=[KnowledgeDocumentRead.model_validate(item) for item in items]
    )


@router.post("/documents", response_model=APIResponse[KnowledgeUploaded], status_code=201)
async def add_document(
    product: ProductKey, body: KnowledgeUpload, session: Session, kb: Kb, user: FreshAdmin
) -> APIResponse[KnowledgeUploaded]:
    """Add a runbook or manual (Markdown, text, PDF, Word, HTML...). kb redacts and indexes it;
    a document with too many secrets in it is held for review."""
    found = await _product(session, product)
    try:
        content = base64.b64decode(body.content_base64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise AppError(
            status_code=HTTP_422,
            code="UPLOAD_INVALID",
            message="The file's content isn't valid base64",
        ) from exc
    try:
        result = await kb.upload(
            found.id,
            filename=body.filename,
            content=content,
            content_type=body.content_type,
            doc_type=body.doc_type,
            title=body.title,
        )
    except KnowledgeAdminError as exc:
        raise _unavailable(exc) from exc
    uploaded = KnowledgeUploaded(
        document_id=result.get("document_id"),
        outcome=str(result.get("outcome", "")),
        chunks=int(result.get("chunks") or 0),
        reason=result.get("reason"),
    )
    await AuditRepository(session).append_block(
        "KNOWLEDGE_DOCUMENT_ADDED",
        {
            "product": found.key,
            "filename": body.filename,
            "doc_type": body.doc_type,
            "document_id": str(uploaded.document_id) if uploaded.document_id else None,
            "outcome": uploaded.outcome,
        },
        actor=AuditActor.user(user.email),
        target_type="knowledge",
        target_id=f"{found.key}/{body.filename}",
        reason=body.reason,
    )
    await session.commit()
    return APIResponse(success=True, data=uploaded)


@router.post("/documents/{document_id}:delete", response_model=APIResponse[None])
async def remove_document(
    product: ProductKey,
    document_id: uuid.UUID,
    body: KnowledgeRemove,
    session: Session,
    kb: Kb,
    user: FreshAdmin,
) -> APIResponse[None]:
    """Remove a document from the knowledge base; the agents stop finding it."""
    found = await _product(session, product)
    try:
        await kb.delete(found.id, document_id)
    except KnowledgeAdminError as exc:
        raise _unavailable(exc) from exc
    await AuditRepository(session).append_block(
        "KNOWLEDGE_DOCUMENT_REMOVED",
        {"product": found.key, "document_id": str(document_id)},
        actor=AuditActor.user(user.email),
        target_type="knowledge",
        target_id=f"{found.key}/{document_id}",
        reason=body.reason,
    )
    await session.commit()
    return APIResponse(success=True, data=None)
