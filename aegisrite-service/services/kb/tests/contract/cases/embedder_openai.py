"""The OpenAI-compatible embedder against a mock that speaks the OpenAI ``/embeddings`` dialect."""

from __future__ import annotations

import json

import httpx

from aegis_kb.embedding.openai import OpenAIEmbedder
from tests.contract.cases.base import EMBEDDER_CASES, EmbedderCase, MockServer, nosleep


def _openai_shape(req: httpx.Request, server: MockServer) -> httpx.Response:
    texts = json.loads(req.content)["input"]
    server.texts_seen.extend(texts)
    server.batch_sizes.append(len(texts))
    rows = [{"object": "embedding", "index": i, "embedding": server.vec(t)} for i, t in enumerate(texts)]
    return httpx.Response(200, json={"object": "list", "data": list(reversed(rows))})  # any order is legal


EMBEDDER_CASES.append(
    EmbedderCase(
        id="openai",
        shape=_openai_shape,
        build=lambda s, dim, batch, tmpl: OpenAIEmbedder(
            "http://model.test/v1",
            api_key="sk-test",
            model="m",
            version=1,
            dim=dim,
            batch_size=batch,
            query_template=tmpl,
            client=s.client(),
            sleep=nosleep,
        ),
        texts_of=lambda r: list(json.loads(r.content)["input"]),
    )
)
