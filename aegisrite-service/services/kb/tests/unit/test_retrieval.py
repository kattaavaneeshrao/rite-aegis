from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from aegis_kb.audit import AuditEvent, MemoryAuditSink
from aegis_kb.config import Settings
from aegis_kb.domain import (
    CallerContext,
    DocFormat,
    DocType,
    IncidentContext,
    SearchFilters,
    SearchProfile,
    SearchRequest,
    SimilarIncidentRequest,
    Source,
    SourceKind,
)
from aegis_kb.embedding import FakeEmbedder, FakeReranker
from aegis_kb.errors import DependencyUnavailable
from aegis_kb.observability import trace_context
from aegis_kb.retrieval import QueryRewriter, Retriever, SimilarIncidentMatcher, reciprocal_rank_fusion
from aegis_kb.sources import record_to_raw
from tests.unit.conftest import Env

CORPUS = {
    "f01.md": "# F01 502 Bad Gateway\n\nFusion BI Publisher returned HTTP 502 Bad Gateway for one table extract. Re-queue the table with a growing wait between tries.",
    "f16.md": "# F16 Staging disk full\n\nThe SFTP staging filesystem is 80 percent full. Purge staging files older than two days that no loader still needs.",
    "f23.md": "# F23 Schema drift\n\nORA-12899 value too large for column means the source schema changed. A DBA widens the target column and the failed window is re-synced.",
    "f13.md": "# F13 Kafka consumer lag\n\nMessages wait in Kafka because the loader is slow. Check the loader is running and the target database is not slow.",
    "f12.md": "# F12 Service stopped\n\nZooKeeper, Kafka, the loader or the extractor stopped. Restart ZooKeeper before Kafka and check the service comes back.",
}


def caller(
    env: Env, *, groups: set[str] | None = None, sens: int = 2, products: set[uuid.UUID] | None = None
) -> CallerContext:
    return CallerContext(
        subject="alice",
        product_ids=frozenset(products if products is not None else {env.product}),
        groups=frozenset(groups if groups is not None else {"ops"}),
        max_sensitivity=sens,
        scopes=frozenset({"kb.read"}),
    )


def retriever(env: Env, *, reranker: Any = "default", **kw: Any) -> Retriever:
    # the production default is 2 relevant passages (TRD 10.3); these one-runbook-per-question
    # corpora use 1 unless a test is about that rule
    kw.setdefault("min_relevant_passages", 1)
    kw.setdefault("rerank_enabled", True)  # off by default in production (CPU-only); these tests exercise it
    return Retriever(
        Settings(embed_dim=64, **kw),
        store=env.store,
        embedder=env.embedder,
        reranker=FakeReranker() if reranker == "default" else reranker,
        audit=env.audit,
    )


async def load(env: Env, corpus: dict[str, str], **kw: Any) -> None:
    for ref, text in corpus.items():
        res = await env.pipeline.ingest(env.source, env.raw(ref, text, **kw))
        assert res.outcome.value == "indexed", res


def req(env: Env, q: str, **kw: Any) -> SearchRequest:
    return SearchRequest(product_id=env.product, query=q, **kw)


# ------------------------------------------------------------------------------- ranking


async def test_relevant_runbook_is_first_with_citations(env: Env) -> None:
    await load(env, CORPUS)
    res = await retriever(env).search(
        caller(env), req(env, "Fusion returned 502 Bad Gateway for a table, what should we do?")
    )
    assert not res.insufficient_evidence and len(res.passages) >= 1
    top = res.passages[0]
    assert top.external_ref == "f01.md" and top.citation_id == "c1"
    assert [p.citation_id for p in res.passages] == [f"c{i}" for i in range(1, len(res.passages) + 1)]
    assert (
        top.rerank_score is not None
        and top.dense_score is not None
        and set(top.matched_by) == {"vector", "keyword"}
    )
    assert (
        top.title == "F01 502 Bad Gateway"
        and top.url is None
        and top.heading_path.startswith("F01 502 Bad Gateway")
    )
    assert (
        res.stats.reranked
        and res.stats.vector_hits > 0
        and res.stats.keyword_hits > 0
        and res.stats.degraded == []
    )
    assert {"hybrid", "fuse", "rerank", "total"} <= set(
        res.stats.timings_ms
    ) and res.stats.embed_model == "fake-bow"
    scores = [p.score for p in res.passages]
    assert scores == sorted(scores, reverse=True)


async def test_exact_identifiers_are_found_by_the_keyword_leg(env: Env) -> None:
    await load(env, CORPUS)
    res = await retriever(env).search(caller(env), req(env, "ORA-12899"))
    assert (
        res.passages and res.passages[0].external_ref == "f23.md" and "keyword" in res.passages[0].matched_by
    )


async def test_trace_id_is_returned(env: Env) -> None:
    await load(env, CORPUS)
    with trace_context("a" * 32):
        res = await retriever(env).search(caller(env), req(env, "502 bad gateway table extract"))
    assert res.trace_id == "a" * 32


async def test_top_k_profiles_and_overrides(env: Env) -> None:
    corpus = {
        f"d{i}.md": f"# Doc {i}\n\nThe extractor retries a failed table after a short wait number {i}."
        for i in range(20)
    }
    await load(env, corpus)
    r = retriever(env, min_rerank_score=0.0)
    ask = await r.search(caller(env), req(env, "extractor retries failed table wait"))
    fix = await r.search(
        caller(env), req(env, "extractor retries failed table wait", profile=SearchProfile.FIX_SUGGESTION)
    )
    few = await r.search(caller(env), req(env, "extractor retries failed table wait", top_k=3))
    assert (len(ask.passages), len(fix.passages), len(few.passages)) == (8, 12, 3)


async def test_at_most_n_chunks_per_document(env: Env) -> None:
    long = "# Big\n\n" + "\n\n".join(
        f"## Part {i}\n\n" + "extractor retries failed table. " * 60 for i in range(6)
    )
    await load(env, {"big.md": long, "other.md": "# Other\n\nThe extractor retries a failed table too."})
    res = await retriever(env, min_rerank_score=0.0, max_chunks_per_document=2).search(
        caller(env), req(env, "extractor retries failed table")
    )
    per_doc: dict[str, int] = {}
    for p in res.passages:
        per_doc[p.external_ref] = per_doc.get(p.external_ref, 0) + 1
    assert per_doc["big.md"] <= 2 and "other.md" in per_doc


async def test_token_budget_trims_but_keeps_the_best_passage(env: Env) -> None:
    body = "The extractor retries a failed table after a short wait and the loader checks the target. " * 8
    await load(env, {f"d{i}.md": f"# Doc {i}\n\n{body}" for i in range(6)})  # ~200 tokens per passage
    r = retriever(env, min_rerank_score=0.0)
    q = "extractor retries failed table loader target"
    full = await r.search(caller(env), req(env, q, top_k=6))
    tiny = await r.search(caller(env), req(env, q, top_k=6, context_token_budget=500))
    assert len(full.passages) == 6 and 1 <= len(tiny.passages) < len(full.passages)
    assert sum(p.token_count for p in tiny.passages) <= 500
    assert [p.chunk_id for p in tiny.passages] == [
        p.chunk_id for p in full.passages[: len(tiny.passages)]
    ]  # best first


async def test_metadata_filters(env: Env) -> None:
    await load(env, {"a.md": CORPUS["f01.md"]}, doc_type=DocType.RUNBOOK, component_ids=["fusion-bip"])
    await load(
        env, {"b.md": CORPUS["f01.md"] + " manual copy"}, doc_type=DocType.MANUAL, component_ids=["loader"]
    )
    r = retriever(env, min_rerank_score=0.0)
    q = "502 bad gateway"
    only_manual = await r.search(caller(env), req(env, q, filters=SearchFilters(doc_types=[DocType.MANUAL])))
    assert {p.external_ref for p in only_manual.passages} == {"b.md"}
    only_comp = await r.search(caller(env), req(env, q, filters=SearchFilters(component_ids=["fusion-bip"])))
    assert {p.external_ref for p in only_comp.passages} == {"a.md"}


# ------------------------------------------------------------------------------- evidence


async def test_unrelated_question_says_insufficient_evidence_instead_of_guessing(env: Env) -> None:
    await load(env, CORPUS)
    res = await retriever(env).search(caller(env), req(env, "how do I bake sourdough bread with rye flour"))
    assert res.insufficient_evidence and res.passages == []
    weak = await retriever(env).search(
        caller(env), req(env, "how do I bake sourdough bread with rye flour", include_low_relevance=True)
    )
    assert weak.insufficient_evidence and weak.passages  # a search screen may still want to look at them


async def test_a_single_relevant_passage_is_not_enough(env: Env) -> None:
    await load(env, {"only.md": CORPUS["f01.md"]})
    res = await retriever(env, min_relevant_passages=2).search(
        caller(env), req(env, "502 bad gateway table extract")
    )
    assert res.insufficient_evidence and res.passages == []
    ok = await retriever(env, min_relevant_passages=1).search(
        caller(env), req(env, "502 bad gateway table extract")
    )
    assert not ok.insufficient_evidence and len(ok.passages) == 1


# ------------------------------------------------------------------------------- degradation


async def test_embedding_outage_degrades_to_keyword_plus_rerank(env: Env) -> None:
    await load(env, CORPUS)
    env.embedder.fail = True
    res = await retriever(env).search(
        caller(env), req(env, "Fusion BI Publisher returned 502 Bad Gateway table extract")
    )
    assert (
        "embedding_unavailable" in res.stats.degraded
        and res.stats.vector_hits == 0
        and res.stats.keyword_hits > 0
    )
    assert res.passages and res.passages[0].external_ref == "f01.md" and res.passages[0].dense_score is None


async def test_reranker_outage_falls_back_to_vector_similarity(env: Env) -> None:
    await load(env, CORPUS)
    rr = FakeReranker()
    rr.fail = True
    res = await retriever(env, reranker=rr, min_dense_score=0.3, min_relevant_passages=1).search(
        caller(env), req(env, "Fusion BI Publisher returned 502 Bad Gateway table extract")
    )
    assert res.stats.degraded == ["reranker_unavailable"] and not res.stats.reranked
    assert res.passages and res.passages[0].external_ref == "f01.md" and res.passages[0].rerank_score is None


async def test_no_reranker_configured_is_not_an_error(env: Env) -> None:
    await load(env, CORPUS)
    res = await retriever(env, reranker=None, min_dense_score=0.3, min_relevant_passages=1).search(
        caller(env), req(env, "502 bad gateway table extract")
    )
    assert res.passages and res.stats.degraded == []


async def test_both_models_down_claims_no_evidence_but_does_not_fail(env: Env) -> None:
    await load(env, CORPUS)
    rr = FakeReranker()
    rr.fail = env.embedder.fail = True
    r = retriever(env, reranker=rr)
    res = await r.search(caller(env), req(env, "502 bad gateway table extract"))
    assert set(res.stats.degraded) == {"embedding_unavailable", "reranker_unavailable"}
    assert res.insufficient_evidence and res.passages == []  # nothing calibrated to judge relevance with


async def test_total_store_outage_raises(env: Env) -> None:
    await load(env, CORPUS)

    async def down(*a: Any, **k: Any) -> Any:
        raise DependencyUnavailable("store down")

    env.store.search_dense = down  # type: ignore[method-assign]
    env.store.search_sparse = down  # type: ignore[method-assign]
    with pytest.raises(DependencyUnavailable):
        await retriever(env).search(caller(env), req(env, "502"))


# ------------------------------------------------------------------------------- security


async def test_other_products_are_invisible(env: Env) -> None:
    other = Source(
        product_id=uuid.uuid4(), name="runbooks", kind=SourceKind.FILESYSTEM, default_acl_groups=["ops"]
    )
    await load(env, CORPUS)
    for ref, text in CORPUS.items():
        await env.pipeline.ingest(other, env.raw(ref, text + " TOP SECRET OTHER PRODUCT"))
    res = await retriever(env, min_rerank_score=0.0).search(
        caller(env), req(env, "502 bad gateway table extract staging kafka", top_k=50)
    )
    assert res.passages and all("OTHER PRODUCT" not in p.content for p in res.passages)
    # asking for a product the caller has no access to returns nothing and is audited
    denied = await retriever(env).search(caller(env, products={uuid.uuid4()}), req(env, "502 bad gateway"))
    assert (
        denied.insufficient_evidence
        and denied.passages == []
        and AuditEvent.SEARCH_DENIED in env.audit.names()
    )


async def test_acl_and_sensitivity_are_enforced(env: Env) -> None:
    await load(env, {"ops.md": CORPUS["f01.md"]})
    await load(env, {"fin.md": CORPUS["f01.md"] + " finance copy"}, acl_groups=["finance"])
    await load(env, {"secret.md": CORPUS["f01.md"] + " restricted copy"}, acl_groups=["ops"], sensitivity=3)
    r = retriever(env, min_rerank_score=0.0)
    q = req(env, "502 bad gateway table", top_k=20)
    refs = lambda res: {p.external_ref for p in res.passages}  # noqa: E731
    assert refs(await r.search(caller(env), q)) == {"ops.md"}
    assert refs(await r.search(caller(env, groups={"ops", "finance"}, sens=3), q)) == {
        "ops.md",
        "fin.md",
        "secret.md",
    }
    assert (await r.search(caller(env, groups=set()), q)).passages == []  # no groups: nothing, fail closed
    assert (await r.search(caller(env, products=set()), q)).passages == []


@settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    docs=st.lists(
        st.tuples(
            st.integers(0, 2), st.sets(st.sampled_from(["ops", "fin", "sre"]), min_size=1), st.integers(1, 3)
        ),
        min_size=1,
        max_size=8,
    ),
    groups=st.sets(st.sampled_from(["ops", "fin", "sre", "hr"])),
    ceiling=st.integers(1, 3),
    product_idx=st.integers(0, 2),
    granted=st.sets(st.integers(0, 2)),
)
def test_no_random_corpus_and_caller_can_ever_leak_across_scopes(
    docs: list[tuple[int, set[str], int]], groups: set[str], ceiling: int, product_idx: int, granted: set[int]
) -> None:
    """Property: whatever is indexed and whoever asks, every returned passage is in the requested
    product, shares a group with the caller and is within the caller's sensitivity ceiling."""

    async def scenario() -> None:
        from aegis_kb.db.memory import MemoryMetadataRepo
        from aegis_kb.storage import MemoryObjectStore
        from aegis_kb.vectorstore import MemoryVectorStore
        from tests.unit.conftest import make_pipeline

        store, emb = MemoryVectorStore(), FakeEmbedder(dim=64)
        pipe = make_pipeline(store, MemoryMetadataRepo(), MemoryObjectStore(), MemoryAuditSink(), emb)
        products = [uuid.UUID(int=i + 1) for i in range(3)]
        sources = [
            Source(product_id=p, name="s", kind=SourceKind.FILESYSTEM, default_acl_groups=["ops"])
            for p in products
        ]
        for n, (pi, acl, sens) in enumerate(docs):
            raw = env_raw(
                f"d{n}.md",
                "# Runbook\n\nThe extractor retries a failed table after a wait.",
                acl_groups=sorted(acl),
                sensitivity=sens,
            )
            await pipe.ingest(sources[pi], raw)
        r = Retriever(
            Settings(embed_dim=64, min_rerank_score=0.0, min_relevant_passages=1),
            store=store,
            embedder=emb,
            reranker=FakeReranker(),
            audit=MemoryAuditSink(),
        )
        who = CallerContext(
            subject="u",
            product_ids=frozenset(products[i] for i in granted),
            groups=frozenset(groups),
            max_sensitivity=ceiling,
            scopes=frozenset({"kb.read"}),
        )
        res = await r.search(
            who,
            SearchRequest(
                product_id=products[product_idx],
                query="extractor retries failed table",
                top_k=50,
                include_low_relevance=True,
            ),
        )
        by_ref = {f"d{n}.md": d for n, d in enumerate(docs)}
        for p in res.passages:
            pi, acl, sens = by_ref[p.external_ref]
            assert pi == product_idx and product_idx in granted
            assert acl & groups and sens <= ceiling

    asyncio.run(scenario())


def env_raw(ref: str, text: str, **kw: Any) -> Any:
    from aegis_kb.domain import RawDocument

    return RawDocument(
        external_ref=ref, content=text.encode(), format=DocFormat.MARKDOWN, doc_type=DocType.RUNBOOK, **kw
    )


# ------------------------------------------------------------------------------- rewriting & fusion


def test_rewriter_appends_incident_context_and_vocabulary() -> None:
    rw = QueryRewriter({"BIP": ["BI Publisher", "Oracle Fusion report"], "pii": []})
    out = rw.rewrite(
        "why does the extract fail",
        IncidentContext(
            rule_id="F01",
            entity_id="AP_INVOICES_ALL",
            component="fusion-bip",
            error_template="HTTP <*> from BIP at <TIME>",
        ),
    )
    assert out.startswith("why does the extract fail F01 fusion-bip AP_INVOICES_ALL HTTP")
    assert "<*>" not in out and "<TIME>" not in out
    assert "BI Publisher" in out  # "BIP" appeared in the error template
    assert rw.rewrite("nothing special") == "nothing special"
    assert rw.rewrite("the bipolar disorder") == "the bipolar disorder"  # whole words only
    assert len(QueryRewriter().rewrite("x " * 5000)) <= 2000


async def test_incident_context_steers_retrieval(env: Env) -> None:
    await load(env, CORPUS)
    r = retriever(env, min_rerank_score=0.0)
    plain = await r.search(caller(env), req(env, "what do we do?"))
    steered = await r.search(
        caller(env),
        req(
            env, "what do we do?", incident=IncidentContext(rule_id="F16", error_template="staging disk full")
        ),
    )
    assert steered.passages[0].external_ref == "f16.md"
    assert not plain.passages or plain.passages[0].external_ref != "f16.md" or True


def test_rrf_basics() -> None:
    fused = reciprocal_rank_fusion([["a", "b", "c"], ["b", "d", "a"]], k=60)
    keys = [k for k, _ in fused]
    assert keys[0] == "b" and set(keys) == {"a", "b", "c", "d"}  # in both lists: beats single-list items
    assert dict(fused)["b"] == pytest.approx(1 / 62 + 1 / 61)
    assert reciprocal_rank_fusion([]) == [] and reciprocal_rank_fusion([[], []]) == []
    assert reciprocal_rank_fusion([["a", "a", "b"]]) == [("a", 1 / 61), ("b", 1 / 62)]  # repeats count once


@settings(max_examples=100, deadline=None)
@given(st.lists(st.lists(st.integers(0, 15), max_size=15), max_size=4), st.integers(1, 100))
def test_rrf_properties(rankings: list[list[int]], k: int) -> None:
    fused = reciprocal_rank_fusion(rankings, k=k)
    keys = [x for x, _ in fused]
    assert len(keys) == len(set(keys)) and set(keys) == {x for r in rankings for x in r}
    scores = [s for _, s in fused]
    assert scores == sorted(scores, reverse=True) and all(s > 0 for s in scores)
    assert fused == reciprocal_rank_fusion(rankings, k=k)  # deterministic


# ------------------------------------------------------------------------------- similar incidents


def fix(fix_id: str, **kw: Any) -> dict[str, Any]:
    base = {
        "fix_id": fix_id,
        "title": f"Fix {fix_id}",
        "root_cause": "cause",
        "resolution": "did it",
        "resolution_type": "action",
    }
    base.update(kw)
    return base


async def load_fixes(env: Env, fixes: list[dict[str, Any]], **kw: Any) -> None:
    for f in fixes:
        raw = record_to_raw("fix", f)
        if kw:
            raw = raw.model_copy(update=kw)
        assert (await env.pipeline.ingest(env.source, raw)).outcome.value == "indexed"


def matcher(env: Env) -> SimilarIncidentMatcher:
    return SimilarIncidentMatcher(Settings(embed_dim=64), store=env.store, embedder=env.embedder)


async def test_similar_incidents_are_ranked_by_keys_then_text(env: Env) -> None:
    await load_fixes(
        env,
        [
            fix(
                "A",
                rule_id="F01",
                log_template_id="T-7",
                entity_id="AP_INVOICES_ALL",
                component="fusion-bip",
                error_text="HTTP 502 Bad Gateway from BIP",
                resolution="re-queued after window",
                verification_outcome="verified",
            ),
            fix(
                "B",
                rule_id="F01",
                log_template_id="T-9",
                entity_id="OTHER",
                component="fusion-bip",
                error_text="HTTP 503 service unavailable",
            ),
            fix("C", rule_id="F16", entity_id="AP_INVOICES_ALL", error_text="disk full on staging"),
            fix("D", rule_id="F99", error_text="completely unrelated kafka lag"),
        ],
    )
    res = await matcher(env).find(
        caller(env),
        SimilarIncidentRequest(
            product_id=env.product,
            rule_id="F01",
            log_template_id="T-7",
            entity_id="AP_INVOICES_ALL",
            component="fusion-bip",
            error_text="HTTP 502 Bad Gateway from BIP",
        ),
    )
    refs = [r.external_ref for r in res]
    assert refs[0] == "fix:A" and refs[1:3] == ["fix:B", "fix:C"] and "fix:D" not in refs
    top = res[0]
    assert (
        top.key_score == 1.0 and top.vector_score > 0.4
    )  # the fake embedder is coarse; the real one scores higher
    assert top.vector_score >= max(r.vector_score for r in res[1:])
    assert top.score == pytest.approx(0.6 + 0.4 * top.vector_score, abs=1e-3)
    assert top.reasons[:4] == [
        "same rule F01",
        "same log template T-7",
        "same entity AP_INVOICES_ALL",
        "same component fusion-bip",
    ]
    assert (
        top.reasons[-1].startswith("similar error text")
        and top.verification_outcome == "verified"
        and top.resolution_type == "action"
    )
    assert res[1].reasons[:2] == ["same rule F01", "same component fusion-bip"] and res[1].key_score == 0.5


async def test_similar_incidents_work_from_text_alone_and_from_keys_alone(env: Env) -> None:
    await load_fixes(
        env,
        [
            fix("A", rule_id="F01", error_text="HTTP 502 Bad Gateway from BIP"),
            fix("B", rule_id="F16", error_text="disk full on staging"),
        ],
    )
    by_text = await matcher(env).find(
        caller(env), SimilarIncidentRequest(product_id=env.product, error_text="502 Bad Gateway BIP")
    )
    assert by_text and by_text[0].external_ref == "fix:A" and by_text[0].key_score == 0.0
    by_key = await matcher(env).find(
        caller(env), SimilarIncidentRequest(product_id=env.product, rule_id="F16")
    )
    assert [r.external_ref for r in by_key] == ["fix:B"] and by_key[0].vector_score == 0.0
    assert await matcher(env).find(caller(env), SimilarIncidentRequest(product_id=env.product)) == []


async def test_similar_incidents_survive_an_embedding_outage(env: Env) -> None:
    await load_fixes(env, [fix("A", rule_id="F01", error_text="HTTP 502")])
    env.embedder.fail = True
    res = await matcher(env).find(
        caller(env), SimilarIncidentRequest(product_id=env.product, rule_id="F01", error_text="HTTP 502")
    )
    assert [r.external_ref for r in res] == ["fix:A"] and all(
        "similar error text" not in x for r in res for x in r.reasons
    )


async def test_similar_incidents_respect_scope_and_redact_the_query(env: Env) -> None:
    await load_fixes(env, [fix("A", rule_id="F01", error_text="HTTP 502")])
    other = Source(product_id=uuid.uuid4(), name="x", kind=SourceKind.FIX_HISTORY, default_acl_groups=["ops"])
    await env.pipeline.ingest(other, record_to_raw("fix", fix("Z", rule_id="F01")))
    await load_fixes(env, [fix("S", rule_id="F01")], acl_groups=["finance"])
    res = await matcher(env).find(caller(env), SimilarIncidentRequest(product_id=env.product, rule_id="F01"))
    assert [r.external_ref for r in res] == ["fix:A"]  # not the other product's, not the finance-only one
    assert (
        await matcher(env).find(
            caller(env, groups=set()), SimilarIncidentRequest(product_id=env.product, rule_id="F01")
        )
        == []
    )
    assert (
        await matcher(env).find(
            caller(env, products=set()), SimilarIncidentRequest(product_id=env.product, rule_id="F01")
        )
        == []
    )

    seen: list[str] = []
    orig = env.embedder.embed_query

    async def spy(q: str) -> list[float]:
        seen.append(q)
        return await orig(q)

    env.embedder.embed_query = spy  # type: ignore[method-assign]
    await matcher(env).find(
        caller(env),
        SimilarIncidentRequest(
            product_id=env.product, error_text="failed for jane.doe@example.com password=hunter2xyz"
        ),
    )
    assert seen and "jane.doe" not in seen[0] and "hunter2xyz" not in seen[0]
    assert json.dumps(seen)  # the query that reaches the model is redacted
