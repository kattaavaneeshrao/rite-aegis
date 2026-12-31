"""Cases for the HTTP rerankers: Cohere, Jina, Voyage and the generic, option-described endpoint.

Each ``shape`` checks the request the way the real API would (path, field names, credential) and answers in the
real response shape, sorted by score descending and in a different order from the one sent, as the hosted APIs do.
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from aegis_kb.embedding.rerank_http import HttpReranker
from tests.contract.cases.base import RERANKER_CASES, MockServer, RerankerCase, Shape, nosleep

KEY = "test-key"


def _sorted_rows(
    server: MockServer, query: str, texts: list[str], *, index: str, score: str
) -> list[dict[str, Any]]:
    server.texts_seen.extend(texts)
    server.batch_sizes.append(len(texts))
    rows = [{index: i, score: server.score(query, t)} for i, t in enumerate(texts)]
    return sorted(rows, key=lambda r: -r[score])


def _hosted_shape(path: str, top_key: str, results_key: str) -> Shape:
    def shape(req: httpx.Request, server: MockServer) -> httpx.Response:
        assert req.url.path == path
        assert req.headers["authorization"] == f"Bearer {KEY}"
        body = json.loads(req.content)
        assert body["model"] == "r" and body[top_key] == len(body["documents"])
        rows = _sorted_rows(server, body["query"], body["documents"], index="index", score="relevance_score")
        return httpx.Response(200, json={results_key: rows})

    return shape


GENERIC_OPTIONS = {
    "_path": "/v1/score",
    "_query_field": "q",
    "_documents_field": "passages",
    "_results_field": "hits",
    "_index_field": "i",
    "_score_field": "s",
    "_auth_header": "X-Api-Key",
    "return_passages": False,
}


def _generic_shape(req: httpx.Request, server: MockServer) -> httpx.Response:
    assert req.url.path == "/v1/score"
    assert req.headers["x-api-key"] == KEY and "authorization" not in req.headers
    body = json.loads(req.content)
    assert (
        body["return_passages"] is False and "_path" not in body
    )  # options are merged, instructions are not
    rows = _sorted_rows(server, body["q"], body["passages"], index="i", score="s")
    return httpx.Response(200, json={"hits": rows})


def _case(case_id: str, shape: Shape, documents_field: str, **kw: Any) -> RerankerCase:
    def build(server: MockServer, batch: int) -> HttpReranker:
        return HttpReranker(
            "http://model.test",
            model="r",
            api_key=KEY,
            batch_size=batch,
            client=server.client(),
            sleep=nosleep,
            **kw,
        )

    return RerankerCase(
        id=case_id,
        shape=shape,
        build=build,
        texts_of=lambda r: list(json.loads(r.content)[documents_field]),
    )


RERANKER_CASES.extend(
    [
        _case("cohere", _hosted_shape("/v2/rerank", "top_n", "results"), "documents", style="cohere"),
        _case("jina", _hosted_shape("/v1/rerank", "top_n", "results"), "documents", style="jina"),
        _case("voyage", _hosted_shape("/v1/rerank", "top_k", "data"), "documents", style="voyage"),
        _case("http", _generic_shape, "passages", style="http", options=GENERIC_OPTIONS),
    ]
)
