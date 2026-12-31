"""Cases for the providers that were already built in: TEI (embedder and reranker). The fake providers are
deterministic stand-ins and are checked directly in the unit tests."""

from __future__ import annotations

import json

import httpx

from aegis_kb.embedding import TeiEmbedder, TeiReranker
from tests.contract.cases.base import (
    EMBEDDER_CASES,
    RERANKER_CASES,
    EmbedderCase,
    MockServer,
    RerankerCase,
    nosleep,
)


def _tei_embed_shape(req: httpx.Request, server: MockServer) -> httpx.Response:
    texts = json.loads(req.content)["inputs"]
    server.texts_seen.extend(texts)
    server.batch_sizes.append(len(texts))
    return httpx.Response(200, json=[server.vec(t) for t in texts])


EMBEDDER_CASES.append(
    EmbedderCase(
        id="tei",
        shape=_tei_embed_shape,
        build=lambda s, dim, batch, tmpl: TeiEmbedder(
            "http://model.test",
            model="m",
            version=1,
            dim=dim,
            batch_size=batch,
            query_template=tmpl,
            client=s.client(),
            sleep=nosleep,
        ),
        texts_of=lambda r: list(json.loads(r.content)["inputs"]),
    )
)


def _tei_rerank_shape(req: httpx.Request, server: MockServer) -> httpx.Response:
    body = json.loads(req.content)
    texts = body["texts"]
    server.texts_seen.extend(texts)
    server.batch_sizes.append(len(texts))
    rows = [{"index": i, "score": server.score(body["query"], t)} for i, t in enumerate(texts)]
    return httpx.Response(200, json=list(reversed(rows)))  # a server may answer in any order


RERANKER_CASES.append(
    RerankerCase(
        id="tei",
        shape=_tei_rerank_shape,
        build=lambda s, batch: TeiReranker(
            "http://model.test", model="r", batch_size=batch, client=s.client(), sleep=nosleep
        ),
        texts_of=lambda r: list(json.loads(r.content)["texts"]),
    )
)
