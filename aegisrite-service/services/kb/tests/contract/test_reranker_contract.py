"""The Reranker contract. Every reranking provider (tei, cohere, jina, voyage, http, local, a plugin) must pass
this whole file unchanged. Cases come from ``tests/contract/cases``."""

from __future__ import annotations

import pytest

from aegis_kb.embedding.base import RerankError
from tests.contract.cases import RERANKER_CASES, MockServer, RerankerCase

QUERY = "purge staging files older than two days"
TEXTS = [
    "Kafka consumer lag keeps growing; check the loader",
    "Staging filesystem is full; purge staging files older than two days",
    "ORA-12899 value too large for column",
    "Purge old files from staging",
]


def make(case: RerankerCase, *, batch: int = 32) -> tuple:  # type: ignore[type-arg]
    server = MockServer(shape=case.shape)
    return case.build(server, batch), server


@pytest.fixture(params=RERANKER_CASES, ids=lambda c: c.id)
def case(request: pytest.FixtureRequest) -> RerankerCase:
    return request.param  # type: ignore[no-any-return]


async def test_one_score_per_text_in_input_order(case: RerankerCase) -> None:
    rr, server = make(case)
    scores = await rr.rerank(QUERY, TEXTS)
    assert len(scores) == len(TEXTS) and all(isinstance(s, float) for s in scores)
    expected = [server.score(QUERY, t) for t in TEXTS]
    assert scores == pytest.approx(
        expected, abs=1e-6
    )  # the answer is matched to its text, not to the order sent
    assert max(range(len(TEXTS)), key=scores.__getitem__) == 1


async def test_scores_are_between_zero_and_one(case: RerankerCase) -> None:
    rr, _ = make(case)
    assert all(0.0 <= s <= 1.0 for s in await rr.rerank(QUERY, TEXTS))


async def test_no_texts_costs_no_request(case: RerankerCase) -> None:
    rr, server = make(case)
    assert await rr.rerank(QUERY, []) == []
    assert server.calls == []


async def test_long_candidate_lists_are_split_into_batches(case: RerankerCase) -> None:
    rr, server = make(case, batch=3)
    texts = [f"{t} {i}" for i, t in enumerate(TEXTS * 2)]  # 8 texts
    scores = await rr.rerank(QUERY, texts)
    assert len(scores) == 8 and max(server.batch_sizes) <= 3
    assert scores == pytest.approx([server.score(QUERY, t) for t in texts], abs=1e-6)


async def test_a_server_error_raises_rerank_error(case: RerankerCase) -> None:
    rr, server = make(case)
    server.failures = [503] * 10
    with pytest.raises(RerankError):
        await rr.rerank(QUERY, TEXTS)
    if not case.retries_transient:
        assert len(server.calls) == 1  # a slow reranker is not retried: retrying doubles the user's wait


async def test_a_bad_request_raises_rerank_error_without_retry(case: RerankerCase) -> None:
    rr, server = make(case)
    server.failures = [401]
    with pytest.raises(RerankError, match="401"):
        await rr.rerank(QUERY, TEXTS)
    assert len(server.calls) == 1


async def test_close_is_safe_to_call_twice(case: RerankerCase) -> None:
    rr, _ = make(case)
    await rr.rerank(QUERY, TEXTS[:1])
    close = getattr(rr, "aclose", None)
    if close is not None:
        await close()
        await close()
