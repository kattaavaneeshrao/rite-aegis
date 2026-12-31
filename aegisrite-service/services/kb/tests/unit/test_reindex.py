from __future__ import annotations

import pytest

from aegis_kb.config import Settings
from aegis_kb.domain import CallerContext, DocFormat, DocType, RawDocument, SearchRequest
from aegis_kb.embedding import FakeEmbedder, FakeReranker
from aegis_kb.ingest.reindex import build_generation
from aegis_kb.retrieval import Retriever
from aegis_kb.vectorstore.base import build_payload, chunk_from_payload
from tests.factories import make_embedded
from tests.unit.conftest import Env

TEXT = {
    "a.md": "# Fusion\n\nFusion returned 502 Bad Gateway for one table. Re-queue the table.",
    "b.md": "# Disk\n\nThe staging filesystem is 80 percent full. Purge staging files.",
}


def test_payload_roundtrip_is_lossless() -> None:
    ec = make_embedded(
        "some content",
        ref="r",
        components=["c1"],
        entities=["E"],
        extra={"rule_id": "F01"},
        heading_path="A > B",
        title="T",
    )
    back = chunk_from_payload(build_payload(ec))
    assert back == ec.chunk


async def test_a_new_generation_with_another_model_and_dimension_can_be_built_evaluated_and_activated(
    env: Env,
) -> None:
    for ref, text in TEXT.items():
        await env.pipeline.ingest(
            env.source,
            RawDocument(
                external_ref=ref,
                content=text.encode(),
                format=DocFormat.MARKDOWN,
                doc_type=DocType.RUNBOOK,
                acl_groups=["ops"],
            ),
        )
    before = await env.store.count()
    old_payloads = {p.chunk_id: p.payload async for batch in env.store.scan() for p in batch}

    new_model = FakeEmbedder(dim=128, model="fake-bow-128", version=2)
    progress: list[int] = []
    result = await build_generation(env.store, new_model, name="next", batch=1, progress=progress.append)
    assert result.points == before and progress[-1] == before and await result.generation.count() == before
    assert await env.store.count() == before  # the old generation keeps serving meanwhile

    # the new generation is searchable (and carries the new model) before it is activated
    settings = Settings(embed_dim=128, min_relevant_passages=1, min_rerank_score=0.0)
    caller = CallerContext(
        subject="e",
        product_ids=frozenset({env.product}),
        groups=frozenset({"ops"}),
        scopes=frozenset({"kb.read"}),
    )
    r = Retriever(
        settings, store=result.generation, embedder=new_model, reranker=FakeReranker(), audit=env.audit
    )
    res = await r.search(caller, SearchRequest(product_id=env.product, query="502 bad gateway table"))
    assert res.passages[0].external_ref == "a.md" and res.stats.embed_model == "fake-bow-128"
    hit = (await result.generation.find(env.flt(), 10))[0].payload
    assert hit["embed_model"] == "fake-bow-128" and hit["embed_version"] == 2
    assert (
        hit["redaction_version"].startswith("r1-") and len(hit["doc_version"]) == 16
    )  # provenance is preserved
    assert (
        hit["content"]
        == old_payloads[next(p for p in old_payloads if old_payloads[p]["content"] == hit["content"])][
            "content"
        ]
    )

    await env.store.activate_generation(result.generation)
    assert env.store.generation == "next" and await env.store.count() == before
    res = await Retriever(
        settings, store=env.store, embedder=new_model, reranker=FakeReranker(), audit=env.audit
    ).search(caller, SearchRequest(product_id=env.product, query="staging filesystem full"))
    assert res.passages[0].external_ref == "b.md"
    with pytest.raises(ValueError):
        await env.store.drop_generation("next")
    await env.store.drop_generation("gen1")


async def test_reindex_of_an_empty_store_is_a_no_op(env: Env) -> None:
    result = await build_generation(env.store, FakeEmbedder(dim=32, model="x"), name="n2")
    assert result.points == 0
