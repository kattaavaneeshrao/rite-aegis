"""The Embedder contract. Every embedding provider (tei, openai, ollama, cohere, local, a plugin) must pass this
whole file unchanged: it is what makes the model behind the pipeline a configuration choice.

Cases come from ``tests/contract/cases``; to hold a new provider to the contract, add a module there."""

from __future__ import annotations

import pytest

from aegis_kb.embedding import FakeEmbedder, Priority
from aegis_kb.embedding.base import EmbeddingError
from tests.contract.cases import EMBEDDER_CASES, EmbedderCase, MockServer
from tests.contract.cases.base import unit_norm

DIM = 16
TEXTS = [f"runbook {i}: purge staging files older than {i} days" for i in range(5)]


def make(case: EmbedderCase, *, dim: int = DIM, batch: int = 64, template: str = "{query}") -> tuple:  # type: ignore[type-arg]
    server = MockServer(shape=case.shape, dim=DIM)
    return case.build(server, dim, batch, template), server


@pytest.fixture(params=EMBEDDER_CASES, ids=lambda c: c.id)
def case(request: pytest.FixtureRequest) -> EmbedderCase:
    return request.param  # type: ignore[no-any-return]


async def test_vectors_have_the_configured_dimension_and_unit_length(case: EmbedderCase) -> None:
    emb, _ = make(case)
    vecs = await emb.embed(TEXTS)
    assert len(vecs) == len(TEXTS)
    assert all(len(v) == DIM and unit_norm(v) for v in vecs)
    assert emb.dim == DIM and emb.model and emb.version >= 1


async def test_order_is_preserved_across_batches(case: EmbedderCase) -> None:
    emb, server = make(case, batch=2)
    vecs = await emb.embed(TEXTS)
    expected = FakeEmbedder(dim=DIM)
    for text, vec in zip(TEXTS, vecs, strict=True):
        assert vec == pytest.approx(expected._vec(text), abs=1e-6), text
    assert server.texts_seen == TEXTS  # every text sent once, in order
    assert server.batch_sizes == [2, 2, 1]


async def test_an_empty_list_costs_no_request(case: EmbedderCase) -> None:
    emb, server = make(case)
    assert await emb.embed([]) == []
    assert server.calls == []


async def test_the_query_template_applies_to_queries_only(case: EmbedderCase) -> None:
    emb, server = make(case, template="Instruct: find runbooks\nQuery: {query}")
    await emb.embed(["a document"])
    await emb.embed_query("502 bad gateway")
    assert server.texts_seen == ["a document", "Instruct: find runbooks\nQuery: 502 bad gateway"]


async def test_queries_use_the_query_mode_when_the_provider_has_one(case: EmbedderCase) -> None:
    emb, server = make(case)
    await emb.embed(["a document"], priority=Priority.INGEST)
    await emb.embed_query("a question")
    doc_mode, query_mode = (case.mode_of(r) for r in server.calls)
    if case.queries_differ_from_documents:
        assert doc_mode is not None and query_mode is not None and doc_mode != query_mode
    else:
        assert doc_mode == query_mode


async def test_dimension_zero_is_learned_from_the_first_answer(case: EmbedderCase) -> None:
    emb, _ = make(case, dim=0)
    assert emb.dim == 0
    vec = await emb.embed_query("anything")
    assert len(vec) == DIM and emb.dim == DIM
    assert len((await emb.embed(["more"]))[0]) == DIM


async def test_a_wrong_dimension_is_refused(case: EmbedderCase) -> None:
    emb, server = make(case)
    server.wrong_dim = True
    with pytest.raises(EmbeddingError, match="dim"):
        await emb.embed(["x"])


async def test_a_transient_failure_is_retried(case: EmbedderCase) -> None:
    emb, server = make(case)
    server.failures = [503, 429]
    vecs = await emb.embed(["x"])
    assert len(vecs) == 1 and len(server.calls) == 3


async def test_a_bad_request_is_not_retried(case: EmbedderCase) -> None:
    emb, server = make(case)
    server.failures = [401]
    with pytest.raises(EmbeddingError, match="401"):
        await emb.embed(["x"])
    assert len(server.calls) == 1


async def test_a_dead_server_opens_the_circuit_and_fails_fast(case: EmbedderCase) -> None:
    emb, server = make(case)
    server.failures = [503] * 100
    for _ in range(3):
        with pytest.raises(EmbeddingError):
            await emb.embed(["x"])
    seen = len(server.calls)
    with pytest.raises(EmbeddingError, match="circuit"):
        await emb.embed(["x"])
    assert len(server.calls) == seen  # the open circuit made no request


async def test_close_is_safe_to_call_twice(case: EmbedderCase) -> None:
    emb, _ = make(case)
    await emb.embed(["x"])
    close = getattr(emb, "aclose", None)
    if close is not None:
        await close()
        await close()
