from __future__ import annotations

import asyncio
import json
import math
from collections.abc import Awaitable, Callable

import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from aegis_kb.embedding import (
    CachedEmbedder,
    CircuitBreaker,
    EmbeddingError,
    FakeEmbedder,
    InMemoryEmbeddingCache,
    Priority,
    RerankError,
    TeiEmbedder,
    TeiReranker,
    encode_document,
    encode_query,
    pack_f16,
    unpack_f16,
)
from aegis_kb.embedding.sparse import term_index, tokenize

DIM = 8


def unit(i: int) -> list[float]:
    v = [0.0] * DIM
    v[i % DIM] = 3.0  # deliberately not normalised: the client must normalise
    return v


async def nosleep(_s: float) -> None:
    return None


Handler = Callable[[httpx.Request], Awaitable[httpx.Response]]


def client_for(handler: Handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url="http://tei", transport=httpx.MockTransport(handler))


def embedder(handler: Handler, **kw: object) -> TeiEmbedder:
    return TeiEmbedder(
        "http://tei", model="m", version=1, dim=DIM, client=client_for(handler), sleep=nosleep, **kw
    )  # type: ignore[arg-type]


# ----------------------------------------------------------------------- batching & shape


async def test_batches_of_64_and_vectors_are_normalised() -> None:
    sizes: list[int] = []

    async def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        assert req.url.path == "/embed" and body["normalize"] is True and body["truncate"] is True
        sizes.append(len(body["inputs"]))
        return httpx.Response(200, json=[unit(i) for i in range(len(body["inputs"]))])

    vecs = await embedder(handler).embed([f"t{i}" for i in range(150)])
    assert sizes == [64, 64, 22] and len(vecs) == 150
    assert all(math.isclose(sum(x * x for x in v), 1.0, rel_tol=1e-9) for v in vecs)


async def test_empty_input_makes_no_request() -> None:
    async def handler(req: httpx.Request) -> httpx.Response:
        raise AssertionError("no request expected")

    assert await embedder(handler).embed([]) == []


@pytest.mark.parametrize(
    "payload",
    [[[1.0, 2.0]], [], {"error": "x"}, [[0.0] * DIM]],
    ids=["wrong-dim", "wrong-count", "not-a-list", "zero-vector"],
)
async def test_bad_responses_are_rejected(payload: object) -> None:
    async def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    with pytest.raises(EmbeddingError):
        await embedder(handler).embed(["a"])


async def test_query_template_is_applied_and_query_is_interactive() -> None:
    seen: list[str] = []

    async def handler(req: httpx.Request) -> httpx.Response:
        seen.extend(json.loads(req.content)["inputs"])
        return httpx.Response(200, json=[unit(1)])

    e = embedder(handler, query_template="Instruct: find runbooks\nQuery: {query}")
    await e.embed_query("502 on table")
    assert seen == ["Instruct: find runbooks\nQuery: 502 on table"]


# ----------------------------------------------------------------------- failure handling


async def test_retries_transient_errors_then_succeeds() -> None:
    calls = 0

    async def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls < 3:
            return httpx.Response(503, text="loading")
        return httpx.Response(200, json=[unit(0)])

    assert len(await embedder(handler).embed(["a"])) == 1 and calls == 3


async def test_connection_errors_are_retried_and_reported() -> None:
    async def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    with pytest.raises(EmbeddingError, match="after retries"):
        await embedder(handler).embed(["a"])


async def test_client_errors_are_not_retried_and_do_not_trip_the_breaker() -> None:
    calls = 0

    async def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(400, text="bad input")

    e = embedder(handler)
    for _ in range(10):
        with pytest.raises(EmbeddingError, match="rejected"):
            await e.embed(["a"])
    assert calls == 10 and e.breaker.state == "closed"


async def test_413_splits_the_batch() -> None:
    async def handler(req: httpx.Request) -> httpx.Response:
        inputs = json.loads(req.content)["inputs"]
        if len(inputs) > 2:
            return httpx.Response(413, text="too large")
        return httpx.Response(200, json=[unit(i) for i in range(len(inputs))])

    assert len(await embedder(handler).embed([str(i) for i in range(7)])) == 7


async def test_single_oversized_input_fails_cleanly() -> None:
    async def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(413)

    with pytest.raises(EmbeddingError, match="too large"):
        await embedder(handler).embed(["x"])


def test_circuit_breaker_opens_then_half_opens_then_closes() -> None:
    now = [0.0]
    b = CircuitBreaker(failures=3, window_s=60, open_s=30, clock=lambda: now[0])
    assert b.allow()
    for _ in range(3):
        b.failure()
    assert b.state == "open" and not b.allow()
    now[0] = 31
    assert b.state == "half_open" and b.allow() and not b.allow()  # exactly one probe
    b.failure()  # probe failed: re-open
    assert b.state == "open"
    now[0] = 62
    assert b.allow()
    b.success()
    assert b.state == "closed" and b.allow()


def test_breaker_ignores_old_failures() -> None:
    now = [0.0]
    b = CircuitBreaker(failures=3, window_s=10, open_s=5, clock=lambda: now[0])
    b.failure()
    b.failure()
    now[0] = 20
    b.failure()
    assert b.state == "closed"


async def test_open_breaker_fails_fast_without_calling_the_server() -> None:
    calls = 0

    async def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503)

    e = embedder(handler, breaker=CircuitBreaker(failures=2, window_s=60, open_s=300))
    with pytest.raises(EmbeddingError):
        await e.embed(["a"])
    before = calls
    with pytest.raises(EmbeddingError, match="circuit is open"):
        await e.embed(["a"])
    assert calls == before


# ----------------------------------------------------------------------- priority


async def test_ingestion_waits_while_an_interactive_call_is_in_flight() -> None:
    release = asyncio.Event()
    order: list[str] = []

    async def handler(req: httpx.Request) -> httpx.Response:
        text = json.loads(req.content)["inputs"][0]
        order.append(f"start:{text}")
        if text == "question":
            await release.wait()
        order.append(f"end:{text}")
        return httpx.Response(200, json=[unit(0)])

    e = embedder(handler)
    interactive = asyncio.create_task(e.embed_query("question"))
    await asyncio.sleep(0.01)
    background = asyncio.create_task(e.embed(["chunk"], priority=Priority.INGEST))
    await asyncio.sleep(0.05)
    assert order == ["start:question"]  # ingestion has not even started
    release.set()
    await asyncio.gather(interactive, background)
    assert order == ["start:question", "end:question", "start:chunk", "end:chunk"]


# ----------------------------------------------------------------------- reranker


async def test_reranker_maps_scores_back_to_input_order() -> None:
    async def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        assert body["query"] == "q" and body["raw_scores"] is False
        return httpx.Response(
            200, json=[{"index": 2, "score": 0.9}, {"index": 0, "score": 0.4}, {"index": 1, "score": 0.1}]
        )

    r = TeiReranker("http://tei", model="r", client=client_for(handler), sleep=nosleep)
    assert await r.rerank("q", ["a", "b", "c"]) == [0.4, 0.1, 0.9]
    assert await r.rerank("q", []) == []


async def test_reranker_splits_large_candidate_lists_into_server_sized_batches() -> None:
    """TEI rejects requests over its --max-client-batch-size (default 32); the retriever sends up to 60."""
    sizes: list[int] = []

    async def handler(req: httpx.Request) -> httpx.Response:
        texts = json.loads(req.content)["texts"]
        if len(texts) > 32:
            return httpx.Response(413, json={"error": "batch size 60 > maximum allowed batch size 32"})
        sizes.append(len(texts))
        # the score encodes the text's own number, so a mix-up of batches would be visible
        return httpx.Response(
            200, json=[{"index": i, "score": int(t.split("-")[1]) / 100} for i, t in enumerate(texts)][::-1]
        )

    r = TeiReranker("http://tei", model="r", batch_size=32, client=client_for(handler), sleep=nosleep)
    scores = await r.rerank("q", [f"text-{i}" for i in range(60)])
    assert sorted(sizes) == [28, 32] and scores == [
        i / 100 for i in range(60)
    ]  # in input order across batches
    assert await TeiReranker("http://tei", model="r", client=client_for(handler)).rerank("q", ["text-1"]) == [
        0.01
    ]


async def test_reranker_failures_surface_as_rerank_error() -> None:
    async def bad_shape(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[{"nope": 1}])

    r = TeiReranker("http://tei", model="r", client=client_for(bad_shape), sleep=nosleep)
    with pytest.raises(RerankError):
        await r.rerank("q", ["a"])

    async def down(req: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    r = TeiReranker("http://tei", model="r", client=client_for(down), sleep=nosleep)
    with pytest.raises(RerankError):
        await r.rerank("q", ["a"])


async def test_health_checks() -> None:
    async def ok(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"model_id": "x"})

    async def down(req: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    assert await embedder(ok).health() is True
    assert await embedder(down).health() is False


# ----------------------------------------------------------------------- cache


async def test_cache_embeds_each_distinct_text_once() -> None:
    inner = FakeEmbedder(dim=16)
    cached = CachedEmbedder(inner, InMemoryEmbeddingCache())
    first = await cached.embed(["alpha", "beta", "alpha"])
    assert inner.texts_embedded == 2 and first[0] == first[2]
    again = await cached.embed(["beta", "gamma"])
    assert inner.texts_embedded == 3  # only "gamma" was new
    assert again[0] == first[1]
    # counted per input position: [alpha, beta, alpha] all miss; then beta hits, gamma misses
    assert (cached.hits, cached.misses) == (1, 4)


async def test_cache_is_keyed_by_model_version_and_skips_queries() -> None:
    cache = InMemoryEmbeddingCache()
    a = CachedEmbedder(FakeEmbedder(dim=16, version=1), cache)
    b = CachedEmbedder(FakeEmbedder(dim=16, version=2), cache)
    await a.embed(["x"])
    await b.embed(["x"])
    assert len(cache) == 2
    inner = FakeEmbedder(dim=16)
    q = CachedEmbedder(inner, InMemoryEmbeddingCache())
    await q.embed_query("x")
    await q.embed_query("x")
    assert inner.calls == 2  # queries are never cached


def test_f16_roundtrip_is_close() -> None:
    vec = [0.1234, -0.5, 0.999, 0.0]
    out = unpack_f16(pack_f16(vec))
    assert len(pack_f16(vec)) == 8
    assert all(math.isclose(a, b, abs_tol=1e-3) for a, b in zip(vec, out, strict=True))


# ----------------------------------------------------------------------- sparse encoder


def test_identifiers_are_indexed_whole_and_by_part() -> None:
    t = tokenize("ORA-12899 on AP_INVOICES_ALL via BIPSessionToken")
    assert "ora-12899" in t and "12899" in t and "ora" in t
    assert "ap_invoices_all" in t and "invoic" in t
    assert "bipsessiontoken" in t and "session" in t and "token" in t


def test_stemming_stopwords_and_numbers() -> None:
    assert tokenize("The extractor retries the tables") == tokenize("extractor retry table")
    assert "the" not in tokenize("the and of")
    assert tokenize("502") == ["502"]


def test_document_and_query_vectors_align() -> None:
    idx, vals = encode_document("Fusion returned 502 Bad Gateway. Retry the table. Retry later.")
    q_idx, q_vals = encode_query("502 gateway retry")
    assert idx == sorted(set(idx)) and len(idx) == len(vals) and all(v > 0 for v in vals)
    assert set(q_idx) <= set(idx) and all(v == 1.0 for v in q_vals)
    # repeated terms are weighted up, but with saturation
    weight = dict(zip(idx, vals, strict=True))
    assert weight[term_index("retri")] > weight[term_index("fusion")]
    assert weight[term_index("retri")] < 2 * weight[term_index("fusion")]
    assert encode_document("the of and") == ([], [])


@settings(max_examples=100, deadline=None)
@given(st.text(max_size=300))
def test_sparse_encoding_is_total_and_well_formed(text: str) -> None:
    idx, vals = encode_document(text)
    assert len(idx) == len(vals) and idx == sorted(set(idx))
    assert all(0 <= i < 2**32 for i in idx) and all(math.isfinite(v) and v > 0 for v in vals)
    assert encode_query(text)[0] == sorted(set(encode_query(text)[0]))
