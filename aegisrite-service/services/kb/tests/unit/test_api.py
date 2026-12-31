from __future__ import annotations

import hashlib
import hmac
import io
import json
import time
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest

from aegis_kb.api.app import create_app
from aegis_kb.audit import MemoryAuditSink
from aegis_kb.config import Settings
from aegis_kb.services import Services, build_services

SECRET = "unit-test-secret-unit-test-secret-1"
PRODUCT = uuid.UUID("00000000-0000-7000-8000-0000000000a1")
OTHER = uuid.UUID("00000000-0000-7000-8000-0000000000b2")
RUNBOOK = "# Fusion runbook\n\n## F01 502 Bad Gateway\n\nFusion BI Publisher returned HTTP 502 Bad Gateway for one table extract. Re-queue the table with a growing wait."


def token(
    *,
    scopes: str = "kb.read kb.write",
    products: list[uuid.UUID] | None = None,
    groups: list[str] | None = None,
    sens: int = 2,
    sub: str = "alice",
    **over: Any,
) -> str:
    claims: dict[str, Any] = {
        "sub": sub,
        "iss": "aegis-api",
        "aud": "aegis-kb",
        "exp": int(time.time()) + 300,
        "product_ids": [str(p) for p in (products if products is not None else [PRODUCT])],
        "groups": groups if groups is not None else ["ops"],
        "max_sensitivity": sens,
        "scopes": scopes,
    }
    claims.update(over)
    return jwt.encode({k: v for k, v in claims.items() if v is not None}, SECRET, algorithm="HS256")


def auth(**kw: Any) -> dict[str, str]:
    return {"Authorization": f"Bearer {token(**kw)}"}


ADMIN = {"scopes": "kb.admin"}


@pytest.fixture
async def svc(tmp_path: Path) -> AsyncIterator[Services]:
    (tmp_path / "kb").mkdir()
    s = Settings(
        env="local",
        vector_backend="memory",
        metadata_backend="memory",
        embed_backend="fake",
        rerank_backend="fake",
        rerank_enabled=True,
        embed_dim=64,
        jwt_secret=SECRET,
        webhook_secret="hook-secret",
        fs_allowed_roots=[tmp_path],
        min_relevant_passages=1,
    )
    services = await build_services(s, audit=MemoryAuditSink())
    yield services
    await services.aclose()


@pytest.fixture
async def client(svc: Services) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(services=svc)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://kb") as c:
        yield c


def base(product: uuid.UUID = PRODUCT) -> str:
    return f"/api/v1/products/{product}"


def idem(key: str | None = None, **kw: Any) -> dict[str, str]:
    return {**auth(**kw), "Idempotency-Key": key or uuid.uuid4().hex}


async def make_fs_source(
    client: httpx.AsyncClient, svc: Services, tmp_path: Path, name: str = "runbooks", **kw: Any
) -> dict[str, Any]:
    root = tmp_path / "kb"
    (root / "fusion.md").write_text(RUNBOOK, encoding="utf-8")
    body = {
        "name": name,
        "kind": "filesystem",
        "config": {"root": str(root)},
        "default_acl_groups": ["ops"],
        **kw,
    }
    r = await client.post(f"{base()}/knowledge-sources", json=body, headers=auth())
    assert r.status_code == 201, r.text
    data: dict[str, Any] = r.json()
    data["etag"] = r.headers["etag"]
    return data


# ------------------------------------------------------------------------------- auth


async def test_missing_and_malformed_tokens_are_rejected_with_problem_json(client: httpx.AsyncClient) -> None:
    for headers in ({}, {"Authorization": "Basic abc"}, {"Authorization": "Bearer not.a.jwt"}):
        r = await client.get(f"{base()}/knowledge-sources", headers=headers)
        assert r.status_code == 401 and r.headers["content-type"].startswith("application/problem+json")
        body = r.json()
        assert body["code"] == "unauthenticated" and body["status"] == 401 and body["trace_id"]


@pytest.mark.parametrize(
    "override",
    [
        {"exp": int(time.time()) - 600},
        {"aud": "someone-else"},
        {"iss": "evil"},
        {"exp": None},
        {"product_ids": ["not-a-uuid"]},
        {"max_sensitivity": 9},
    ],
    ids=["expired", "wrong-aud", "wrong-iss", "no-exp", "bad-product", "bad-sensitivity"],
)
async def test_invalid_claims_are_rejected(client: httpx.AsyncClient, override: dict[str, Any]) -> None:
    r = await client.get(f"{base()}/knowledge-sources", headers=auth(**override))
    assert r.status_code == 401


async def test_wrong_algorithm_and_signature_are_rejected(client: httpx.AsyncClient) -> None:
    forged = jwt.encode(
        {
            "sub": "x",
            "iss": "aegis-api",
            "aud": "aegis-kb",
            "exp": int(time.time()) + 60,
            "scopes": "kb.admin",
            "groups": ["ops"],
            "product_ids": [str(PRODUCT)],
        },
        "wrong-key" * 5,
        algorithm="HS256",
    )
    none_alg = jwt.encode({"sub": "x"}, "", algorithm="none")
    for t in (forged, none_alg):
        r = await client.get(f"{base()}/knowledge-sources", headers={"Authorization": f"Bearer {t}"})
        assert r.status_code == 401


async def test_scopes_and_products_are_enforced(client: httpx.AsyncClient) -> None:
    body = {"name": "x", "kind": "upload"}
    assert (
        await client.post(f"{base()}/knowledge-sources", json=body, headers=auth(scopes="kb.read"))
    ).status_code == 403
    assert (
        await client.get(f"{base()}/knowledge-sources", headers=auth(scopes="kb.write"))
    ).status_code == 403
    assert (await client.get(f"{base(OTHER)}/knowledge-sources", headers=auth())).status_code == 403
    assert (
        await client.get(f"{base()}/knowledge-sources", headers=auth(**ADMIN))
    ).status_code == 200  # admin implies the others
    r = await client.get(f"{base(OTHER)}/knowledge/stats", headers=auth())
    assert r.status_code == 403 and r.json()["code"] == "policy_denied"


async def test_trace_context_is_honoured_and_returned(client: httpx.AsyncClient) -> None:
    tid = "ab" * 16
    r = await client.get("/healthz", headers={"traceparent": f"00-{tid}-{'cd' * 8}-01"})
    assert r.headers["traceparent"].split("-")[1] == tid
    r = await client.get(f"{base()}/knowledge-sources", headers={"traceparent": f"00-{tid}-{'cd' * 8}-01"})
    assert r.json()["trace_id"] == tid  # problems carry the trace id
    assert client.headers.get("traceparent") is None
    r2 = await client.get("/healthz", headers={"traceparent": "garbage"})
    assert len(r2.headers["traceparent"].split("-")[1]) == 32  # malformed header: a fresh trace


# ------------------------------------------------------------------------------- sources


async def test_source_lifecycle_with_etags(client: httpx.AsyncClient, svc: Services, tmp_path: Path) -> None:
    src = await make_fs_source(client, svc, tmp_path)
    sid = src["source_id"]
    assert src["default_acl_groups"] == ["ops"] and src["paused"] is False and src["etag"].startswith('W/"')
    assert (
        await client.post(
            f"{base()}/knowledge-sources", json={"name": "runbooks", "kind": "upload"}, headers=auth()
        )
    ).status_code == 409

    got = await client.get(f"{base()}/knowledge-sources/{sid}", headers=auth())
    assert got.status_code == 200 and got.headers["etag"] == src["etag"]
    assert [
        s["source_id"] for s in (await client.get(f"{base()}/knowledge-sources", headers=auth())).json()
    ] == [sid]

    # configuration edits are optimistic-concurrency controlled
    patch = {"default_acl_groups": ["ops", "sre"], "sensitivity": 2}
    r = await client.patch(f"{base()}/knowledge-sources/{sid}", json=patch, headers=auth())
    assert r.status_code == 428 and r.json()["code"] == "precondition_required"
    r = await client.patch(
        f"{base()}/knowledge-sources/{sid}", json=patch, headers={**auth(), "If-Match": 'W/"1"'}
    )
    assert r.status_code == 412
    r = await client.patch(
        f"{base()}/knowledge-sources/{sid}", json=patch, headers={**auth(), "If-Match": src["etag"]}
    )
    assert (
        r.status_code == 200
        and r.json()["default_acl_groups"] == ["ops", "sre"]
        and r.headers["etag"] != src["etag"]
    )
    stale = await client.patch(
        f"{base()}/knowledge-sources/{sid}",
        json={"paused": True},
        headers={**auth(), "If-Match": src["etag"]},
    )
    assert stale.status_code == 412  # the old ETag no longer matches

    assert (await client.delete(f"{base()}/knowledge-sources/{sid}", headers=auth())).status_code == 428
    r = await client.delete(f"{base()}/knowledge-sources/{sid}", headers={**auth(), "If-Match": "*"})
    assert r.status_code == 204
    assert (await client.get(f"{base()}/knowledge-sources/{sid}", headers=auth())).status_code == 404


@pytest.mark.parametrize(
    ("body", "fragment"),
    [
        (
            {"name": "a", "kind": "filesystem", "config": {"root": "/definitely/not/allowed"}},
            "outside the allowed",
        ),
        ({"name": "a", "kind": "filesystem", "config": {"bogus": 1, "root": "x"}}, "unknown config keys"),
        (
            {"name": "a", "kind": "upload", "config": {"redaction": {"extra_patterns": {"x": "(a+)+$"}}}},
            "unsafe",
        ),
        (
            {"name": "a", "kind": "upload", "config": {"redaction": {"extra_patterns": {"x": "[unclosed"}}}},
            "not a valid regular",
        ),
        ({"name": "a", "kind": "upload", "config": {"redaction": {"extra_patterns": {"x": ".*"}}}}, "unsafe"),
        ({"name": "a", "kind": "upload", "config": {"redaction": {"surprise": 1}}}, "accepts only"),
        (
            {"name": "a", "kind": "upload", "config": {"webhook_secret_ref": "lower-case"}},
            "NAME of an environment",
        ),
        ({"name": "a", "kind": "upload", "config": {"include": ["x"]}}, "unknown config keys"),
        ({"name": "a", "kind": "git", "config": {"repo": "x", "branch": "--evil"}}, "outside the allowed"),
        ({"name": "a", "kind": "upload", "default_acl_groups": ["ops"] * 3, "sensitivity": 9}, "validation"),
        ({"name": "", "kind": "upload"}, "validation"),
        ({"name": "a", "kind": "mystery"}, "validation"),
        ({"name": "a", "kind": "upload", "extra": 1}, "validation"),
    ],
)
async def test_invalid_source_definitions_are_rejected(
    client: httpx.AsyncClient, body: dict[str, Any], fragment: str
) -> None:
    r = await client.post(f"{base()}/knowledge-sources", json=body, headers=auth())
    assert r.status_code == 422, r.text
    assert fragment.lower() in json.dumps(r.json()).lower()


async def test_filesystem_config_is_checked_by_the_connector(
    client: httpx.AsyncClient, tmp_path: Path
) -> None:
    (tmp_path / "kb").mkdir(exist_ok=True)
    cfg = {"root": str(tmp_path / "kb"), "default_doc_type": "nope"}
    r = await client.post(
        f"{base()}/knowledge-sources", json={"name": "a", "kind": "filesystem", "config": cfg}, headers=auth()
    )
    assert r.status_code == 422 and "doc type" in r.json()["detail"]
    cfg = {"root": str(tmp_path / "kb"), "include": ["x"] * 80}
    r = await client.post(
        f"{base()}/knowledge-sources", json={"name": "a", "kind": "filesystem", "config": cfg}, headers=auth()
    )
    assert r.status_code == 422 and "list of at most" in r.json()["detail"]
    r = await client.post(
        f"{base()}/knowledge-sources",
        json={"name": "a", "kind": "filesystem", "config": {"root": str(tmp_path / "kb" / ".." / "..")}},
        headers=auth(),
    )
    assert r.status_code == 422 and "outside the allowed" in r.json()["detail"]


async def test_valid_product_specific_redaction_config_is_accepted(client: httpx.AsyncClient) -> None:
    body = {
        "name": "r",
        "kind": "upload",
        "config": {
            "redaction": {"masked_columns": ["SALARY"], "extra_patterns": {"client_code": r"\bCLI-\d{6}\b"}}
        },
    }
    assert (await client.post(f"{base()}/knowledge-sources", json=body, headers=auth())).status_code == 201


# ------------------------------------------------------------------------------- sync + worker end to end


async def test_sync_is_idempotent_and_runs_through_the_worker(
    client: httpx.AsyncClient, svc: Services, tmp_path: Path
) -> None:
    src = await make_fs_source(client, svc, tmp_path)
    url = f"{base()}/knowledge-sources/{src['source_id']}:sync"
    assert (await client.post(url, headers=auth())).status_code == 400  # Idempotency-Key is required
    r1 = await client.post(url, headers=idem("k1"))
    assert r1.status_code == 202 and r1.json()["status"] == "queued" and r1.json()["coalesced"] is False
    r2 = await client.post(url, headers=idem("k1"))
    assert (
        r2.status_code == 202
        and r2.json()["run_id"] == r1.json()["run_id"]
        and r2.headers["idempotent-replayed"] == "true"
    )
    r3 = await client.post(url, json={"full": True}, headers=idem("k1"))
    assert r3.status_code == 422 and r3.json()["code"] == "idempotency_key_reuse"
    r4 = await client.post(url, headers=idem("k2"))  # a new key while one is queued: coalesced, no second run
    assert r4.json()["run_id"] == r1.json()["run_id"] and r4.json()["coalesced"] is True

    assert await svc.worker().run_once() is not None
    run = (await client.get(f"{base()}/sync-runs/{r1.json()['run_id']}", headers=auth())).json()
    assert run["status"] == "succeeded" and run["counters"]["indexed"] == 1
    assert (
        await client.get(f"{base()}/knowledge-sources/{src['source_id']}/sync-runs", headers=auth())
    ).json()[0]["run_id"] == run["run_id"]

    res = await client.post(
        f"{base()}/knowledge/search",
        json={"query": "Fusion returned 502 Bad Gateway for a table"},
        headers=auth(),
    )
    body = res.json()
    assert (
        res.status_code == 200
        and not body["insufficient_evidence"]
        and body["passages"][0]["external_ref"] == "fusion.md"
    )
    assert body["passages"][0]["citation_id"] == "c1" and body["trace_id"]
    got = (await client.get(f"{base()}/knowledge-sources/{src['source_id']}", headers=auth())).json()
    assert got["documents"] == {"indexed": 1} and got["last_sync_at"]


async def test_sync_preconditions(client: httpx.AsyncClient, svc: Services, tmp_path: Path) -> None:
    up = (
        await client.post(f"{base()}/knowledge-sources", json={"name": "u", "kind": "upload"}, headers=auth())
    ).json()
    r = await client.post(f"{base()}/knowledge-sources/{up['source_id']}:sync", headers=idem())
    assert r.status_code == 422 and "nothing to pull" in r.json()["detail"]
    src = await make_fs_source(client, svc, tmp_path)
    await client.patch(
        f"{base()}/knowledge-sources/{src['source_id']}",
        json={"paused": True},
        headers={**auth(), "If-Match": src["etag"]},
    )
    r = await client.post(f"{base()}/knowledge-sources/{src['source_id']}:sync", headers=idem())
    assert r.status_code == 409
    assert (
        await client.post(f"{base()}/knowledge-sources/{uuid.uuid4()}:sync", headers=idem())
    ).status_code == 404


async def test_runs_can_be_cancelled_and_are_scoped(
    client: httpx.AsyncClient, svc: Services, tmp_path: Path
) -> None:
    src = await make_fs_source(client, svc, tmp_path)
    run = (await client.post(f"{base()}/knowledge-sources/{src['source_id']}:sync", headers=idem())).json()
    r = await client.post(f"{base()}/sync-runs/{run['run_id']}:cancel", headers=auth())
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    assert (
        await client.post(f"{base()}/sync-runs/{run['run_id']}:cancel", headers=auth())
    ).status_code == 409
    assert (await client.get(f"{base()}/sync-runs/{uuid.uuid4()}", headers=auth())).status_code == 404
    assert await svc.worker().run_once() is None  # nothing left to do


async def test_webhook_triggers_a_sync_only_with_a_valid_signature(
    client: httpx.AsyncClient, svc: Services, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = await make_fs_source(client, svc, tmp_path)
    url = f"/hooks/kb/{PRODUCT}/{src['source_id']}"
    body = b'{"event":"page_updated"}'

    def headers(
        secret: bytes = b"hook-secret", ts: int | None = None, delivery: str = "d-1"
    ) -> dict[str, str]:
        stamp = str(ts if ts is not None else int(time.time()))
        sig = "sha256=" + hmac.new(secret, stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
        return {"X-Aegis-Timestamp": stamp, "X-Aegis-Delivery": delivery, "X-Aegis-Signature": sig}

    assert (await client.post(url, content=body, headers=headers(b"wrong"))).status_code == 401
    assert (
        await client.post(url, content=body, headers=headers(ts=int(time.time()) - 3600))
    ).status_code == 401  # replayed old request
    assert (await client.post(url, content=body, headers={})).status_code == 401
    ok = await client.post(url, content=body, headers=headers())
    assert ok.status_code == 202 and ok.json()["queued"] is True
    dup = await client.post(url, content=body, headers=headers())
    assert dup.status_code == 200 and dup.json()["duplicate"] is True  # same delivery id
    again = await client.post(url, content=body, headers=headers(delivery="d-2"))
    assert again.json()["coalesced"] is True and again.json()["run_id"] == ok.json()["run_id"]
    assert (
        await client.post(f"/hooks/kb/{PRODUCT}/{uuid.uuid4()}", content=body, headers=headers())
    ).status_code == 404

    # a per-source secret replaces the global one
    monkeypatch.setenv("KB_HOOK_SECRET_X", "per-source")
    s2 = await client.post(
        f"{base()}/knowledge-sources",
        json={"name": "other", "kind": "upload", "config": {"webhook_secret_ref": "KB_HOOK_SECRET_X"}},
        headers=auth(),
    )
    u2 = f"/hooks/kb/{PRODUCT}/{s2.json()['source_id']}"
    assert (await client.post(u2, content=body, headers=headers(b"hook-secret"))).status_code == 401
    assert (await client.post(u2, content=body, headers=headers(b"per-source"))).status_code == 202
    monkeypatch.delenv("KB_HOOK_SECRET_X")
    assert (
        await client.post(u2, content=body, headers=headers(b"per-source", delivery="d-9"))
    ).status_code == 404  # secret not set: hook disabled
    # over the webhook limit: refused before the body is read (review S4-02)
    assert (await client.post(url, content=b"x" * 70_000, headers=headers())).status_code == 413


# ------------------------------------------------------------------------------- uploads, records, documents


def upload(
    client: httpx.AsyncClient,
    *,
    name: str = "runbook.md",
    content: bytes = RUNBOOK.encode(),
    acl: str = "ops",
    headers: dict[str, str] | None = None,
    **form: Any,
) -> Any:
    return client.post(
        f"{base()}/knowledge/documents",
        files={"file": (name, io.BytesIO(content), "text/markdown")},
        data={"acl_groups": acl, **form},
        headers=headers or idem(),
    )


async def test_upload_indexes_and_is_idempotent(client: httpx.AsyncClient) -> None:
    r = await upload(client, headers=idem("u1"), component_ids="fusion-bip", title="Fusion runbook")
    assert r.status_code == 201 and r.json()["outcome"] == "indexed" and r.json()["chunks"] >= 1
    again = await upload(client, headers=idem("u1"), component_ids="fusion-bip", title="Fusion runbook")
    assert (
        again.status_code == 201
        and again.headers["idempotent-replayed"] == "true"
        and again.json()["document_id"] == r.json()["document_id"]
    )
    different = await upload(
        client,
        content=b"# Other\n\ncompletely different words",
        headers=idem("u1"),
        component_ids="fusion-bip",
        title="Fusion runbook",
    )
    assert different.status_code == 422 and different.json()["code"] == "idempotency_key_reuse"
    res = await client.post(
        f"{base()}/knowledge/search", json={"query": "502 bad gateway table extract"}, headers=auth()
    )
    assert res.json()["passages"][0]["title"] == "Fusion runbook"
    # a document nobody may see is not found for this caller
    await upload(
        client,
        acl="finance",
        name="fin.md",
        content=b"# Fin\n\npayroll cutoff procedure for finance",
        headers=idem(),
    )
    res = await client.post(
        f"{base()}/knowledge/search", json={"query": "payroll cutoff procedure"}, headers=auth()
    )
    assert all(p["external_ref"] != "fin.md" for p in res.json()["passages"])


async def test_upload_validation(client: httpx.AsyncClient, svc: Services) -> None:
    assert (await upload(client, headers=auth())).status_code == 400  # no idempotency key
    assert (
        await upload(client, acl="  ,")
    ).status_code == 422  # no ACL groups: never silently world-readable
    assert (await upload(client, name="photo.png", content=b"\x89PNG....")).status_code == 422
    big = await upload(client, content=b"x" * (svc.settings.max_document_bytes + 1))
    assert big.status_code == 413 and big.json()["code"] == "payload_too_large"
    assert (await upload(client, sensitivity=7)).status_code == 422
    bad_pdf = await upload(client, name="x.pdf", content=b"%PDF-1.4 not really")
    assert bad_pdf.status_code == 422 and "rejected" in bad_pdf.json()["detail"]
    r = await client.post(f"{base()}/knowledge/documents", data={"acl_groups": "ops"}, headers=idem())
    assert r.status_code == 422  # no file


async def test_embedding_outage_on_upload_is_a_503_not_a_lost_document(
    client: httpx.AsyncClient, svc: Services
) -> None:
    svc.embedder.inner.fail = True  # type: ignore[attr-defined]
    r = await upload(client)
    assert r.status_code == 503 and r.json()["code"] == "dependency_unavailable"
    svc.embedder.inner.fail = False  # type: ignore[attr-defined]
    assert (await upload(client)).status_code == 201  # a retry then succeeds


async def test_quarantine_visibility_and_release(client: httpx.AsyncClient) -> None:
    leaky = ("# Env\n\n" + "\n".join(f"password=secret{i}value" for i in range(6))).encode()
    r = await upload(client, name="env.md", content=leaky)
    assert r.status_code == 201 and r.json()["outcome"] == "quarantined"
    doc_id = r.json()["document_id"]
    listing = await client.get(f"{base()}/knowledge/documents", headers=auth())
    assert listing.json()["items"] == []  # ordinary readers never see quarantined documents
    assert (await client.get(f"{base()}/knowledge/documents/{doc_id}", headers=auth())).status_code == 404
    admin = await client.get(f"{base()}/knowledge/documents?status=quarantined", headers=auth(**ADMIN))
    item = admin.json()["items"][0]
    assert (
        item["quarantine_reason"].startswith("sensitive_content")
        and item["title"] is None
        and item["chunk_count"] == 0
    )

    assert (
        await client.post(f"{base()}/knowledge/documents/{doc_id}:release", headers=auth())
    ).status_code == 403
    rel = await client.post(f"{base()}/knowledge/documents/{doc_id}:release", headers=auth(**ADMIN))
    assert rel.status_code == 200 and rel.json()["released"] is True
    again = await upload(client, name="env.md", content=leaky)
    assert again.json()["outcome"] == "indexed"
    res = await client.post(
        f"{base()}/knowledge/search",
        json={"query": "password secret value env", "include_low_relevance": True},
        headers=auth(),
    )
    assert "secret0value" not in res.text and "REDACTED:SECRET" in res.text

    key = b"# K\n\n-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----"
    k = await upload(client, name="key.md", content=key)
    assert k.json()["outcome"] == "quarantined"
    assert (
        await client.post(
            f"{base()}/knowledge/documents/{k.json()['document_id']}:release", headers=auth(**ADMIN)
        )
    ).status_code == 422
    assert (
        await client.post(f"{base()}/knowledge/documents/{uuid.uuid4()}:release", headers=auth(**ADMIN))
    ).status_code == 404


async def test_document_listing_filters_pagination_and_delete(client: httpx.AsyncClient) -> None:
    for i in range(5):
        await upload(
            client,
            name=f"d{i}.md",
            content=f"# D{i}\n\nextractor retries a failed table {i}".encode(),
            headers=idem(),
        )
    page1 = (await client.get(f"{base()}/knowledge/documents?limit=2", headers=auth())).json()
    assert len(page1["items"]) == 2 and page1["next_cursor"]
    page2 = (
        await client.get(
            f"{base()}/knowledge/documents?limit=2&cursor={page1['next_cursor']}", headers=auth()
        )
    ).json()
    assert not {d["document_id"] for d in page1["items"]} & {d["document_id"] for d in page2["items"]}
    assert (
        await client.get(f"{base()}/knowledge/documents?cursor=garbage", headers=auth())
    ).status_code == 422
    assert (
        len((await client.get(f"{base()}/knowledge/documents?prefix=d3", headers=auth())).json()["items"])
        == 1
    )
    assert (await client.get(f"{base()}/knowledge/documents?status=bogus", headers=auth())).status_code == 422

    d = page1["items"][0]
    assert (await client.get(f"{base()}/knowledge/documents/{d['document_id']}", headers=auth())).json()[
        "external_ref"
    ] == d["external_ref"]
    assert (
        await client.delete(f"{base()}/knowledge/documents/{d['document_id']}", headers=auth())
    ).status_code == 204
    assert (
        await client.delete(f"{base()}/knowledge/documents/{d['document_id']}", headers=auth())
    ).status_code == 404
    stats = (await client.get(f"{base()}/knowledge/stats", headers=auth())).json()
    assert (
        stats["documents"]["indexed"] == 4 and stats["vectors"] >= 4 and stats["embed_model"] == "BAAI/bge-m3"
    )


async def test_records_and_similar_incidents(client: httpx.AsyncClient) -> None:
    fixes = [
        {
            "fix_id": "A",
            "title": "BIP 502",
            "rule_id": "F01",
            "component": "fusion-bip",
            "error_text": "HTTP 502 Bad Gateway",
            "root_cause": "Fusion patching",
            "resolution": "re-queued",
            "resolution_type": "action",
            "verification_outcome": "verified",
        },
        {
            "fix_id": "B",
            "title": "Disk full",
            "rule_id": "F16",
            "root_cause": "staging",
            "resolution": "purged",
            "resolution_type": "action",
        },
        {"title": "no id at all"},
        {"fix_id": "C", "title": "bad", "root_cause": "x", "resolution": "y", "resolution_type": "magic"},
    ]
    r = await client.post(
        f"{base()}/knowledge/records",
        json={"kind": "fix", "acl_groups": ["ops"], "records": fixes},
        headers=idem(),
    )
    assert r.status_code == 200
    outcomes = [x["outcome"] for x in r.json()["results"]]
    assert outcomes == ["indexed", "indexed", "rejected", "dead"]
    sim = await client.post(
        f"{base()}/knowledge/similar-incidents",
        json={"rule_id": "F01", "error_text": "HTTP 502 Bad Gateway"},
        headers=auth(),
    )
    assert (
        sim.status_code == 200
        and sim.json()[0]["external_ref"] == "fix:A"
        and sim.json()[0]["verification_outcome"] == "verified"
    )
    assert "same rule F01" in sim.json()[0]["reasons"]
    bad = await client.post(
        f"{base()}/knowledge/records",
        json={"kind": "nope", "acl_groups": ["ops"], "records": [{}]},
        headers=idem(),
    )
    assert bad.status_code == 422
    assert (
        await client.post(
            f"{base()}/knowledge/records",
            json={"kind": "fix", "acl_groups": [], "records": [{}]},
            headers=idem(),
        )
    ).status_code == 422
    assert (
        await client.post(
            f"{base()}/knowledge/similar-incidents", json={"rule_id": "F01"}, headers=auth(products=[OTHER])
        )
    ).status_code == 403


async def test_dead_letters_can_be_retried_by_an_admin(
    client: httpx.AsyncClient, svc: Services, tmp_path: Path
) -> None:
    src = await make_fs_source(client, svc, tmp_path)
    (tmp_path / "kb" / "broken.pdf").write_bytes(b"%PDF-1.4 junk")
    await client.post(f"{base()}/knowledge-sources/{src['source_id']}:sync", headers=idem())
    await svc.worker().run_once()
    dead = (await client.get(f"{base()}/knowledge/documents?status=dead", headers=auth(**ADMIN))).json()[
        "items"
    ]
    assert [d["external_ref"] for d in dead] == ["broken.pdf"] and dead[0]["last_error"]
    url = f"{base()}/knowledge-sources/{src['source_id']}/dead-letters:retry"
    assert (await client.post(url, headers=auth())).status_code == 403
    assert (await client.post(url, headers=auth(**ADMIN))).json() == {"reset": 1}
    failed = (await client.get(f"{base()}/knowledge/documents?status=failed", headers=auth(**ADMIN))).json()[
        "items"
    ]
    assert failed[0]["attempts"] == 0


async def test_deleting_a_source_removes_its_documents(
    client: httpx.AsyncClient, svc: Services, tmp_path: Path
) -> None:
    src = await make_fs_source(client, svc, tmp_path)
    await client.post(f"{base()}/knowledge-sources/{src['source_id']}:sync", headers=idem())
    await svc.worker().run_once()
    assert await svc.store.count(PRODUCT) >= 1
    stale = await client.delete(
        f"{base()}/knowledge-sources/{src['source_id']}", headers={**auth(), "If-Match": src["etag"]}
    )
    assert (
        stale.status_code == 412
    )  # the sync updated the source (cursor, last_sync_at): the old ETag is stale
    fresh = (await client.get(f"{base()}/knowledge-sources/{src['source_id']}", headers=auth())).headers[
        "etag"
    ]
    assert (
        await client.delete(
            f"{base()}/knowledge-sources/{src['source_id']}", headers={**auth(), "If-Match": fresh}
        )
    ).status_code == 204
    assert await svc.store.count(PRODUCT) == 0


# ------------------------------------------------------------------------------- search


async def test_search_endpoint_contract(client: httpx.AsyncClient) -> None:
    await upload(client)
    ok = await client.post(
        f"{base()}/knowledge/search",
        json={
            "query": "502 bad gateway table extract",
            "profile": "fix_suggestion",
            "top_k": 3,
            "filters": {"doc_types": ["runbook"]},
            "incident": {"rule_id": "F01"},
        },
        headers=auth(),
    )
    assert (
        ok.status_code == 200
        and ok.json()["stats"]["embed_model"] == "BAAI/bge-m3"
        and ok.json()["stats"]["reranked"] is True
    )
    none = await client.post(
        f"{base()}/knowledge/search", json={"query": "how to bake sourdough bread"}, headers=auth()
    )
    assert none.json()["insufficient_evidence"] is True and none.json()["passages"] == []
    for bad in (
        {},
        {"query": ""},
        {"query": "x", "top_k": 500},
        {"query": "x", "product_id": str(OTHER)},
        {"query": "x", "profile": "wild"},
    ):
        assert (await client.post(f"{base()}/knowledge/search", json=bad, headers=auth())).status_code == 422
    r = await client.post(f"{base()}/knowledge/search", json={"query": "x"}, headers=auth(groups=[]))
    assert r.status_code == 200 and r.json()["passages"] == [] and r.json()["insufficient_evidence"] is True


# ------------------------------------------------------------------------------- ops, errors


async def test_health_ready_and_metrics(client: httpx.AsyncClient, svc: Services) -> None:
    assert (await client.get("/healthz")).json() == {"status": "ok"}
    ready = await client.get("/readyz")
    assert (
        ready.status_code == 200
        and ready.json()["status"] == "ready"
        and ready.json()["checks"]["postgres"] == "ok"
    )

    async def down() -> bool:
        return False

    svc.store.health = down  # type: ignore[method-assign]
    r = await client.get("/readyz")
    assert (
        r.status_code == 503
        and r.json()["status"] == "not_ready"
        and r.json()["checks"]["vector_store"] == "down"
    )
    m = await client.get("/metrics")
    assert m.status_code == 200 and "aegis_kb_ingest_documents_total" in m.text


async def test_unknown_routes_wrong_methods_and_validation_use_problem_json(
    client: httpx.AsyncClient,
) -> None:
    r = await client.get("/nope")
    assert (
        r.status_code == 404
        and r.json()["code"] == "not_found"
        and r.headers["content-type"].startswith("application/problem+json")
    )
    r = await client.delete("/healthz")
    assert r.status_code == 405 and r.json()["code"] == "method_not_allowed"
    r = await client.get(f"{base()}/knowledge/documents/not-a-uuid", headers=auth())
    assert r.status_code == 422 and r.json()["errors"][0]["loc"]


async def test_unexpected_errors_never_leak_internals(svc: Services) -> None:
    async def boom(*a: Any, **k: Any) -> Any:
        raise RuntimeError("secret internal detail: password=hunter2xyz")

    svc.repo.list_sources = boom  # type: ignore[method-assign]
    app = create_app(services=svc)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://kb"
    ) as c:
        r = await c.get(f"{base()}/knowledge-sources", headers=auth())
    assert (
        r.status_code == 500
        and r.json()["code"] == "internal_error"
        and "hunter2xyz" not in r.text
        and "RuntimeError" not in r.text
    )


async def test_auth_can_be_disabled_only_for_local_development(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="only allowed"):
        Settings(env="prod", auth_disabled=True, jwt_secret="x" * 32)
    s = Settings(
        env="local",
        auth_disabled=True,
        vector_backend="memory",
        metadata_backend="memory",
        embed_backend="fake",
        rerank_backend="fake",
        embed_dim=64,
    )
    services = await build_services(s)
    app = create_app(services=services)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://kb") as c:
        assert (
            await c.get(f"{base()}/knowledge-sources")
        ).status_code == 403  # dev caller holds no products unless it names them
        r = await c.get(f"{base()}/knowledge-sources", headers={"X-Dev-Product-Ids": str(PRODUCT)})
        assert r.status_code == 200
        assert (
            await c.get(f"{base()}/knowledge-sources", headers={"X-Dev-Product-Ids": "oops"})
        ).status_code == 401
    await services.aclose()


def test_production_settings_refuse_fakes_and_missing_secrets() -> None:
    with pytest.raises(ValueError, match="local/dev only"):
        Settings(env="prod", embed_backend="fake", jwt_secret="x" * 32)
    with pytest.raises(ValueError, match="JWT_SECRET"):
        Settings(env="prod")
    with pytest.raises(ValueError, match="PUBLIC_KEY"):
        Settings(env="prod", jwt_algorithm="RS256")
    with pytest.raises(ValueError, match="below"):
        Settings(chunk_min_tokens=900, chunk_max_tokens=800)
    assert Settings(env="prod", jwt_secret="x" * 32).env == "prod"


# --------------------------------------------------------------- review S4-02 and S4-05


async def test_a_body_without_a_valid_token_is_refused_before_it_is_read(
    client: httpx.AsyncClient,
) -> None:
    """S4-02: FastAPI reads a body before the route's token check, so the guard checks first."""
    reads = 0

    async def body() -> AsyncIterator[bytes]:
        nonlocal reads
        for _ in range(64):
            reads += 1
            yield b"x" * 65536

    upload = await client.post(
        f"{base()}/knowledge/documents",
        content=body(),
        headers={"content-type": "multipart/form-data; boundary=b"},
    )
    assert (upload.status_code, upload.json()["code"]) == (401, "unauthenticated")
    records = await client.post(
        f"{base()}/knowledge/records",
        content=b'{"kind": "fix_history", "records": []}',
        headers={"Authorization": "Bearer not-a-token", "content-type": "application/json"},
    )
    assert (records.status_code, records.json()["code"]) == (401, "unauthenticated")
    assert reads <= 1  # nothing past what the transport sends to start the request


async def test_a_body_over_the_limit_is_refused(client: httpx.AsyncClient, svc: Services) -> None:
    limit = svc.settings.max_request_bytes
    declared = await client.post(
        f"{base()}/knowledge/search",
        content=b"{}",
        headers={**auth(), "content-type": "application/json", "content-length": str(limit + 1)},
    )
    assert (declared.status_code, declared.json()["code"]) == (413, "payload_too_large")

    async def streamed() -> AsyncIterator[bytes]:
        for _ in range(limit // 65536 + 2):
            yield b" " * 65536

    chunked = await client.post(
        f"{base()}/knowledge/search",
        content=streamed(),
        headers={**auth(), "content-type": "application/json"},
    )
    assert (chunked.status_code, chunked.json()["code"]) == (413, "payload_too_large")


async def test_a_source_loaded_with_a_vocabulary_can_still_be_edited(
    client: httpx.AsyncClient, svc: Services, tmp_path: Path
) -> None:
    """S4-05: load-pack stores the product's vocabulary in each source's config; the API used to
    refuse any edit of such a source as an unknown config key."""
    src = await make_fs_source(client, svc, tmp_path)
    sid = src["source_id"]
    stored = await svc.repo.get_source(PRODUCT, uuid.UUID(sid))
    assert stored is not None
    stored.config["vocabulary"] = {"bip": ["BI Publisher"], "wms": ["warehouse"]}
    await svc.repo.save_source(stored)
    current = await client.get(f"{base()}/knowledge-sources/{sid}", headers=auth())

    paused = await client.patch(
        f"{base()}/knowledge-sources/{sid}",
        json={"paused": True},
        headers={**auth(), "If-Match": current.headers["etag"]},
    )
    assert paused.status_code == 200, paused.text
    assert paused.json()["config"]["vocabulary"] == {"bip": ["BI Publisher"], "wms": ["warehouse"]}


@pytest.mark.parametrize(
    "vocabulary",
    [["bip"], {"bip": "BI Publisher"}, {"": ["x"]}, {"bip": [""]}, {f"t{i}": ["x"] for i in range(501)}],
)
async def test_a_malformed_vocabulary_is_refused(
    client: httpx.AsyncClient, svc: Services, tmp_path: Path, vocabulary: Any
) -> None:
    src = await make_fs_source(client, svc, tmp_path)
    config = {**src["config"], "vocabulary": vocabulary}
    r = await client.patch(
        f"{base()}/knowledge-sources/{src['source_id']}",
        json={"config": config},
        headers={**auth(), "If-Match": src["etag"]},
    )
    assert (r.status_code, r.json()["code"]) == (422, "validation_failed")


# --------------------------------------------------------------- review S4-04


async def test_an_edit_made_during_a_sync_survives_the_end_of_the_sync(
    client: httpx.AsyncClient, svc: Services, tmp_path: Path
) -> None:
    """S4-04: the worker read the source when the run started and wrote all of it back when the run ended,
    reverting a PATCH made in between."""
    from aegis_kb.ingest import SyncWorker
    from aegis_kb.sources import build_connector

    src = await make_fs_source(client, svc, tmp_path)
    sid = src["source_id"]
    edited: list[int] = []

    class EditsMidSync:
        def __init__(self, inner: Any) -> None:
            self.inner = inner

        async def list_documents(self, cursor: Any) -> Any:
            return await self.inner.list_documents(cursor)

        async def fetch(self, ref: Any) -> Any:
            current = await client.get(f"{base()}/knowledge-sources/{sid}", headers=auth())
            r = await client.patch(
                f"{base()}/knowledge-sources/{sid}",
                json={"paused": True, "default_acl_groups": ["sre"], "sensitivity": 3},
                headers={**auth(), "If-Match": current.headers["etag"]},
            )
            edited.append(r.status_code)
            return await self.inner.fetch(ref)

    worker = SyncWorker(
        svc.settings,
        svc.repo,
        svc.pipeline,
        connector_factory=lambda s, roots: EditsMidSync(build_connector(s, roots)),
    )
    await client.post(f"{base()}/knowledge-sources/{sid}:sync", headers=idem())
    run = await worker.run_once()
    assert run is not None and edited == [200]
    after = (await client.get(f"{base()}/knowledge-sources/{sid}", headers=auth())).json()
    assert after["paused"] is True and after["default_acl_groups"] == ["sre"] and after["sensitivity"] == 3
    assert after["last_sync_at"]  # the sync's own bookkeeping is still recorded


async def test_two_edits_sent_with_the_same_etag_cannot_both_win(
    client: httpx.AsyncClient, svc: Services, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S4-04: the If-Match check and the save were separate steps, so two PATCHes that both read the
    source before either saved both passed the check and the later one silently overwrote the first."""
    import asyncio

    src = await make_fs_source(client, svc, tmp_path)
    sid = src["source_id"]
    real = svc.repo.get_source
    loaded = 0
    both_loaded = asyncio.Event()

    async def get_source(product_id: uuid.UUID, source_id: uuid.UUID) -> Any:
        nonlocal loaded
        found = await real(product_id, source_id)
        loaded += 1
        if loaded <= 2:  # hold each PATCH after its check until both have read the same version
            if loaded == 2:
                both_loaded.set()
            await both_loaded.wait()
        return found

    monkeypatch.setattr(svc.repo, "get_source", get_source)
    headers = {**auth(), "If-Match": src["etag"]}
    url = f"{base()}/knowledge-sources/{sid}"
    a, b = await asyncio.gather(
        client.patch(url, json={"paused": True}, headers=headers),
        client.patch(url, json={"default_acl_groups": ["sre"]}, headers=headers),
    )
    assert sorted([a.status_code, b.status_code]) == [200, 412]
    loser = a if a.status_code == 412 else b
    assert loser.json()["code"] == "precondition_failed"
    after = (await client.get(url, headers=auth())).json()
    won_pause = a.status_code == 200
    assert after["paused"] is won_pause and after["default_acl_groups"] == (["ops"] if won_pause else ["sre"])
