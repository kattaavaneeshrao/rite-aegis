"""An application's knowledge in the console (story A-05): runbooks and manuals an Admin adds or
removes, kept in the knowledge base; fault documents sent there by a pack import and by each rule
saved in the Catalog.

The client is tested against a stand-in for kb (httpx's mock transport); the API with a fake
(tests/fake_knowledge.py). Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

import base64
import json
import uuid
from types import SimpleNamespace

import httpx
import jwt
import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.knowledge.admin import KnowledgeAdmin, KnowledgeAdminError, fault_of_rule
from app.services.packs import PACKS_DIR, pack_file_path
from tests.fake_knowledge import FakeKnowledgeAdmin
from tests.helpers import auth_headers
from tests.incident_helpers import audit_count

PRODUCT_ID = uuid.uuid4()


def kb_answering(handler: object) -> KnowledgeAdmin:
    return KnowledgeAdmin(transport=httpx.MockTransport(handler))  # type: ignore[arg-type]


# --- The client, against a stand-in for kb ---


async def test_an_upload_goes_to_kb_readable_by_the_agents_with_a_write_token() -> None:
    seen: list[httpx.Request] = []

    def kb(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json={"document_id": str(uuid.uuid4()), "outcome": "indexed"})

    await kb_answering(kb).upload(
        PRODUCT_ID,
        filename="r1-requeue.md",
        content=b"# R1 Re-queue a table",
        content_type="text/markdown",
        doc_type="runbook",
        title="R1",
    )

    [request] = seen
    assert request.url.path == f"/api/v1/products/{PRODUCT_ID}/knowledge/documents"
    body = request.content.decode()
    assert 'name="acl_groups"\r\n\r\naegis-ops' in body and "# R1 Re-queue a table" in body
    token = request.headers["authorization"].removeprefix("Bearer ")
    claims = jwt.decode(
        token, settings.kb_jwt_secret, algorithms=["HS256"], audience=settings.kb_jwt_audience
    )
    assert claims["scopes"] == ["kb.read", "kb.write"]
    assert claims["product_ids"] == [str(PRODUCT_ID)]


async def test_every_command_to_kb_carries_an_idempotency_key() -> None:
    """kb refuses a write without one (400 idempotency_key_required): found live, when an approved
    fix record could never reach the knowledge base."""
    seen: list[httpx.Request] = []

    def kb(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/documents"):
            return httpx.Response(201, json={"document_id": str(uuid.uuid4())})
        return httpx.Response(200, json={"results": [{"outcome": "indexed"}]})

    admin = kb_answering(kb)
    await admin.upload(
        PRODUCT_ID,
        filename="r1.md",
        content=b"# R1",
        content_type="text/markdown",
        doc_type="runbook",
        title=None,
    )
    await admin.push_faults(PRODUCT_ID, [{"kind": "fault", "item_id": "F01"}])
    record = {"fix_id": "INC-F01-1", "title": "502 on INV_SUPPLY"}
    await admin.push_fix(PRODUCT_ID, record)
    await admin.push_fix(PRODUCT_ID, record)
    await admin.push_fix(PRODUCT_ID, {**record, "title": "edited"})

    keys = [r.headers.get("idempotency-key") for r in seen]
    assert all(keys), keys
    upload_key, catalog_key, fix_a, fix_again, fix_edited = keys
    assert upload_key and upload_key.startswith("upload:")
    assert catalog_key and catalog_key.startswith("catalog:")
    assert fix_a == fix_again  # a retry of the same record is the same command
    assert fix_a != fix_edited  # an edited record is a new one
    assert fix_a and fix_a.startswith("fix:INC-F01-1:") and len(fix_a) <= 128


async def test_documents_are_read_page_by_page() -> None:
    pages = iter(
        [
            {"items": [{"external_ref": "a"}], "next_cursor": "next"},
            {"items": [{"external_ref": "b"}], "next_cursor": None},
        ]
    )
    asked: list[str | None] = []

    def kb(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.params.get("cursor"))
        return httpx.Response(200, json=next(pages))

    found = await kb_answering(kb).documents(PRODUCT_ID)
    assert [d["external_ref"] for d in found] == ["a", "b"]
    assert asked == [None, "next"]


async def test_kbs_refusal_and_its_absence_are_told_apart() -> None:
    def refuses(request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"error": {"message": "cannot tell what kind of document"}})

    with pytest.raises(KnowledgeAdminError, match="refused: cannot tell what kind of document"):
        await kb_answering(refuses).delete(PRODUCT_ID, uuid.uuid4())

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")

    with pytest.raises(KnowledgeAdminError, match="can't be reached"):
        await kb_answering(down).documents(PRODUCT_ID)


async def test_fault_documents_go_as_catalog_records() -> None:
    sent: list[dict[str, object]] = []

    def kb(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"source_id": str(uuid.uuid4()), "results": []})

    faults = [{"kind": "fault", "item_id": f"F{n:02d}", "title": "x"} for n in range(250)]
    assert await kb_answering(kb).push_faults(PRODUCT_ID, faults) == 250
    assert [len(batch["records"]) for batch in sent] == [200, 50]  # type: ignore[arg-type]
    assert sent[0]["kind"] == "catalog" and sent[0]["acl_groups"] == ["aegis-ops"]


def test_a_rule_saved_in_the_catalog_becomes_a_fault_document() -> None:
    rule = SimpleNamespace(
        code="F37",
        name="Lock timeout",
        signature="The loader waits on a lock",
        component="Loader",
        default_priority="HIGH",
        default_tier="approve",
        detection={"entity": "entity_id"},
        action_plan=[{"code": "A01", "parameters": {"table": "{entity}"}}],
    )
    item = fault_of_rule(rule)
    assert (item["kind"], item["item_id"], item["severity"], item["tier"]) == (
        "fault",
        "F37",
        "high",
        "approve",
    )
    assert item["action_plan"][0]["code"] == "A01"


# --- The API (PostgreSQL, in CI) ---


async def test_an_admin_adds_lists_and_removes_a_runbook(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    fake_kb: FakeKnowledgeAdmin,
) -> None:
    url = "/api/v1/products/RITESYNC/knowledge/documents"
    body = {
        "filename": "r1-requeue.md",
        "content_base64": base64.b64encode(b"# R1 Re-queue a table").decode(),
        "content_type": "text/markdown",
        "doc_type": "runbook",
        "reason": "The support team's runbook",
    }
    operator = await auth_headers(db_client, "Operator")
    assert (await db_client.post(url, json=body, headers=operator)).status_code == 403

    admin = await auth_headers(db_client, "Admin")
    added = await db_client.post(url, json=body, headers=admin)
    assert added.status_code == 201, added.text
    assert added.json()["data"]["outcome"] == "indexed"
    [upload] = fake_kb.uploads
    assert (upload["filename"], upload["content"]) == ("r1-requeue.md", b"# R1 Re-queue a table")
    assert await audit_count(session_factory, "KNOWLEDGE_DOCUMENT_ADDED") == 1

    document_id = uuid.uuid4()
    fake_kb.documents_held = [
        {
            "document_id": str(document_id),
            "external_ref": "upload:r1-requeue.md",
            "doc_type": "runbook",
            "status": "indexed",
            "chunk_count": 3,
            "updated_at": "2026-10-19T12:00:00+00:00",
        }
    ]
    listed = (await db_client.get(url, headers=operator)).json()["data"]
    assert [d["external_ref"] for d in listed] == ["upload:r1-requeue.md"]

    removed = await db_client.post(
        f"{url}/{document_id}:delete", json={"reason": "Replaced by R1 v2"}, headers=admin
    )
    assert removed.status_code == 200 and fake_kb.deleted == [document_id]
    assert await audit_count(session_factory, "KNOWLEDGE_DOCUMENT_REMOVED") == 1


async def test_with_kb_down_the_console_is_told(
    db_client: AsyncClient, fake_kb: FakeKnowledgeAdmin
) -> None:
    fake_kb.down = True
    headers = await auth_headers(db_client, "Admin")
    resp = await db_client.get("/api/v1/products/RITESYNC/knowledge/documents", headers=headers)
    assert (resp.status_code, resp.json()["error"]["code"]) == (503, "KB_UNAVAILABLE")


async def test_a_pack_import_sends_its_fault_documents_to_kb(
    db_client: AsyncClient, fake_kb: FakeKnowledgeAdmin
) -> None:
    document = json.loads(pack_file_path(PACKS_DIR / "ritesync").read_text(encoding="utf-8"))
    admin = await auth_headers(db_client, "Admin")
    done = await db_client.post(
        "/api/v1/products/RITESYNC/pack:import",
        json={"pack": document, "reason": "Set up RiteSync"},
        headers=admin,
    )
    assert done.json()["data"]["knowledge"] == "7 fault documents sent to the knowledge base"
    assert [f["item_id"] for f in fake_kb.faults] == [f["item_id"] for f in document["faults"]]

    fake_kb.down = True
    again = await db_client.post(
        "/api/v1/products/RITESYNC/pack:import",
        json={"pack": document, "reason": "Again"},
        headers=admin,
    )
    assert again.status_code == 200  # the catalog is saved either way
    assert again.json()["data"]["knowledge"].startswith("Not sent to the knowledge base")
