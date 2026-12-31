"""The Cohere embedder against a mock that speaks the Cohere v2 ``/v2/embed`` dialect."""

from __future__ import annotations

import json

import httpx

from aegis_kb.embedding.cohere import CohereEmbedder
from tests.contract.cases.base import EMBEDDER_CASES, EmbedderCase, MockServer, nosleep


def _cohere_shape(req: httpx.Request, server: MockServer) -> httpx.Response:
    texts = json.loads(req.content)["texts"]
    server.texts_seen.extend(texts)
    server.batch_sizes.append(len(texts))
    return httpx.Response(
        200, json={"id": "x", "texts": texts, "embeddings": {"float": [server.vec(t) for t in texts]}}
    )


EMBEDDER_CASES.append(
    EmbedderCase(
        id="cohere",
        shape=_cohere_shape,
        build=lambda s, dim, batch, tmpl: CohereEmbedder(
            "http://model.test",
            api_key="co-test",
            model="m",
            version=1,
            dim=dim,
            batch_size=batch,
            query_template=tmpl,
            client=s.client(),
            sleep=nosleep,
        ),
        texts_of=lambda r: list(json.loads(r.content)["texts"]),
        mode_of=lambda r: json.loads(r.content)["input_type"],
        queries_differ_from_documents=True,
    )
)
