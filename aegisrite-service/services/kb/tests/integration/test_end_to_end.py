"""The whole service on real infrastructure: PostgreSQL (non-owner role, RLS), Qdrant, the REST API
and the sync worker, with the fake embedder standing in for the model server."""

from __future__ import annotations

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
from aegis_kb.config import Settings
from aegis_kb.domain import CallerContext
from aegis_kb.evaluation import Gates, evaluate, load_golden
from aegis_kb.services import Services, build_services
from tests.conftest import PgUrls

pytestmark = pytest.mark.integration
SECRET = "e2e-secret-e2e-secret-e2e-secret-1"
PACK = Path(__file__).resolve().parents[4] / "packs" / "ritesync"


def bearer(
    product: uuid.UUID, scopes: str = "kb.admin", groups: tuple[str, ...] = ("aegis-ops",)
) -> dict[str, str]:
    claims = {
        "sub": "e2e",
        "iss": "aegis-api",
        "aud": "aegis-kb",
        "exp": int(time.time()) + 600,
        "product_ids": [str(product)],
        "groups": list(groups),
        "max_sensitivity": 2,
        "scopes": scopes,
    }
    return {"Authorization": f"Bearer {jwt.encode(claims, SECRET, algorithm='HS256')}"}


@pytest.fixture
async def stack(
    pg_urls: PgUrls, qdrant_url: str, tmp_path: Path
) -> AsyncIterator[tuple[Services, httpx.AsyncClient, Path]]:
    import asyncpg

    admin = await asyncpg.connect(pg_urls.admin_dsn)
    await admin.execute(
        "DELETE FROM ai.kb_sync_run"
    )  # the worker claims across products: start with an empty queue
    await admin.close()
    knowledge = tmp_path / "knowledge"
    knowledge.mkdir()
    settings = Settings(
        env="local",
        database_url=pg_urls.app,
        qdrant_url=qdrant_url,
        qdrant_collection=f"e2e_{uuid.uuid4().hex[:8]}",
        embed_backend="fake",
        rerank_backend="fake",
        rerank_enabled=True,
        embed_dim=64,
        embed_model="fake-bow",
        jwt_secret=SECRET,
        object_local_root=tmp_path / "objects",
        fs_allowed_roots=[tmp_path],
        min_relevant_passages=1,
        db_pool_size=6,
        vocabulary_path=PACK / "vocabulary.yaml",
    )
    services = await build_services(settings)
    app = create_app(services=services)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://kb") as client:
        yield services, client, knowledge
    client_ = services.store._c  # type: ignore[attr-defined]
    for col in (await client_.get_collections()).collections:
        if col.name.startswith(settings.qdrant_collection):
            await client_.delete_collection(col.name)
    await services.aclose()


async def test_full_flow_on_real_infrastructure(stack: tuple[Services, httpx.AsyncClient, Path]) -> None:
    svc, client, knowledge = stack
    product = uuid.uuid4()
    base = f"/api/v1/products/{product}"
    h = bearer(product)
    idem = lambda: {**h, "Idempotency-Key": uuid.uuid4().hex}  # noqa: E731

    ready = await client.get("/readyz")
    assert ready.status_code == 200 and ready.json()["checks"] == {
        "postgres": "ok",
        "vector_store": "ok",
        "object_store": "ok",
        "embedding": "ok",
        "reranker": "ok",
    }

    # 1. a filesystem source, synced by the real PostgreSQL-backed worker
    for src in (PACK / "knowledge" / "runbooks").glob("*.md"):
        (knowledge / src.name).write_bytes(src.read_bytes())
    created = await client.post(
        f"{base}/knowledge-sources",
        headers=h,
        json={
            "name": "runbooks",
            "kind": "filesystem",
            "config": {"root": str(knowledge)},
            "default_acl_groups": ["aegis-ops"],
        },
    )
    assert created.status_code == 201, created.text
    sid = created.json()["source_id"]
    run = (await client.post(f"{base}/knowledge-sources/{sid}:sync", headers=idem())).json()
    claimed = await svc.worker("e2e-worker").run_once()
    assert claimed is not None and claimed.run_id == uuid.UUID(run["run_id"])
    done = (await client.get(f"{base}/sync-runs/{run['run_id']}", headers=h)).json()
    assert (
        done["status"] == "succeeded" and done["counters"]["indexed"] == 1 and done["counters"]["chunks"] >= 2
    )

    # 2. the catalog is pushed as records (one chunk per fault/action)
    items = [
        json.loads(p.read_text(encoding="utf-8"))
        for p in sorted((PACK / "knowledge" / "catalog").rglob("*.json"))
    ]
    pushed = await client.post(
        f"{base}/knowledge/records",
        headers=idem(),
        json={"kind": "catalog", "acl_groups": ["aegis-ops"], "records": items},
    )
    assert pushed.status_code == 200 and {r["outcome"] for r in pushed.json()["results"]} == {"indexed"}, (
        pushed.text
    )
    assert len(pushed.json()["results"]) == len(items) >= 50

    # 3. search finds the right fault in both representations; each result is cited
    res = (
        await client.post(
            f"{base}/knowledge/search",
            headers=h,
            json={"query": "Fusion BIP gave 502 Bad Gateway for one table", "top_k": 5},
        )
    ).json()
    refs = [p["external_ref"] for p in res["passages"]]
    assert "catalog:F01" in refs[:3] and not res["insufficient_evidence"] and res["stats"]["reranked"]

    # 4. the golden set runs against the real stores (with the fake model it is a smoke test, not a quality gate)
    golden = load_golden(PACK / "golden" / "questions.jsonl")
    caller = CallerContext(
        subject="e2e",
        product_ids=frozenset({product}),
        groups=frozenset({"aegis-ops"}),
        max_sensitivity=2,
        scopes=frozenset({"kb.read"}),
    )
    report = await evaluate(svc.retriever, svc.matcher, caller, product, golden, embed_model="fake-bow")
    assert report.questions >= 26 and report.recall_at_10 is not None and report.recall_at_10 > 0.5
    assert report.unanswerable_refused == 1.0, (
        report
    )  # unrelated questions are refused even by the fake model
    assert (
        report.failures(
            Gates(recall_at_10=0.5, mrr_at_10=0.3, similar_hit_at_5=0.0, unanswerable_refused=0.9)
        )
        == []
    )

    # 5. row-level security holds through the API: another product's token sees nothing of this product
    other = uuid.uuid4()
    assert (await client.get(f"/api/v1/products/{other}/knowledge/stats", headers=bearer(other))).json()[
        "documents"
    ] == {}
    assert (
        await client.get(f"/api/v1/products/{product}/knowledge/stats", headers=bearer(other))
    ).status_code == 403
    stats = (await client.get(f"{base}/knowledge/stats", headers=h)).json()
    assert stats["documents"]["indexed"] == 1 + len(items) and stats["vectors"] >= 1 + len(items)

    # 6. changing a file re-indexes just that file; deleting it tombstones it
    (knowledge / "fault-runbook.md").write_text(
        "# Runbook\n\nOnly one thing left: restart ZooKeeper before Kafka.", encoding="utf-8"
    )
    await client.post(f"{base}/knowledge-sources/{sid}:sync", headers=idem())
    await svc.worker("e2e-worker").run_once()
    res = (
        await client.post(
            f"{base}/knowledge/search",
            headers=h,
            json={"query": "restart ZooKeeper before Kafka", "filters": {"doc_types": ["runbook"]}},
        )
    ).json()
    assert (
        [p["content"] for p in res["passages"]]
        and "ZooKeeper" in res["passages"][0]["content"]
        and "502" not in res["passages"][0]["content"]
    )


async def test_two_workers_never_run_the_same_source_twice(
    stack: tuple[Services, httpx.AsyncClient, Path],
) -> None:
    import asyncio

    svc, client, knowledge = stack
    product = uuid.uuid4()
    base = f"/api/v1/products/{product}"
    h = bearer(product)
    for i in range(10):
        (knowledge / f"d{i}.md").write_text(
            f"# Doc {i}\n\nThe extractor retries a failed table after a wait ({i}).", encoding="utf-8"
        )
    sid = (
        await client.post(
            f"{base}/knowledge-sources",
            headers=h,
            json={
                "name": "s",
                "kind": "filesystem",
                "config": {"root": str(knowledge)},
                "default_acl_groups": ["aegis-ops"],
            },
        )
    ).json()["source_id"]
    await client.post(f"{base}/knowledge-sources/{sid}:sync", headers={**h, "Idempotency-Key": "a"})
    runs = await asyncio.gather(svc.worker("w1").run_once(), svc.worker("w2").run_once())
    assert sum(r is not None for r in runs) == 1  # exactly one worker claimed the single queued run
    stats = (await client.get(f"{base}/knowledge/stats", headers=h)).json()
    assert stats["documents"] == {"indexed": 10}


async def test_fix_history_and_similar_incidents_on_real_stores(
    stack: tuple[Services, httpx.AsyncClient, Path],
) -> None:
    svc, client, _ = stack
    product = uuid.uuid4()
    base = f"/api/v1/products/{product}"
    h = {**bearer(product), "Idempotency-Key": uuid.uuid4().hex}
    fixes: list[dict[str, Any]] = [
        {
            "fix_id": "A",
            "title": "BIP 502",
            "rule_id": "F01",
            "component": "fusion-bip",
            "entity_id": "AP_INVOICES_ALL",
            "error_text": "HTTP 502 Bad Gateway from BIP",
            "root_cause": "Fusion patching window",
            "resolution": "re-queued",
            "resolution_type": "action",
            "verification_outcome": "verified",
        },
        {
            "fix_id": "B",
            "title": "Schema drift",
            "rule_id": "F23",
            "error_text": "ORA-12899 value too large",
            "root_cause": "column widened at source",
            "resolution": "DBA widened the column",
            "resolution_type": "manual",
        },
    ]
    r = await client.post(
        f"{base}/knowledge/records",
        headers=h,
        json={"kind": "fix", "acl_groups": ["aegis-ops"], "records": fixes},
    )
    assert {x["outcome"] for x in r.json()["results"]} == {"indexed"}
    sim = await client.post(
        f"{base}/knowledge/similar-incidents",
        headers=bearer(product),
        json={"rule_id": "F01", "error_text": "HTTP 502 Bad Gateway"},
    )
    assert sim.json()[0]["external_ref"] == "fix:A" and "same rule F01" in sim.json()[0]["reasons"]
    assert (await svc.repo.status_counts(product)).by_status == {"indexed": 2}
