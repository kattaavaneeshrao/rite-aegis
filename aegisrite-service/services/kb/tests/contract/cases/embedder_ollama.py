"""The Ollama embedder against a mock that speaks Ollama's native ``/api/embed`` dialect."""

from __future__ import annotations

import json

import httpx

from aegis_kb.embedding.ollama import OllamaEmbedder
from tests.contract.cases.base import EMBEDDER_CASES, EmbedderCase, MockServer, nosleep


def _ollama_shape(req: httpx.Request, server: MockServer) -> httpx.Response:
    texts = json.loads(req.content)["input"]
    server.texts_seen.extend(texts)
    server.batch_sizes.append(len(texts))
    return httpx.Response(200, json={"model": "m", "embeddings": [server.vec(t) for t in texts]})


EMBEDDER_CASES.append(
    EmbedderCase(
        id="ollama",
        shape=_ollama_shape,
        build=lambda s, dim, batch, tmpl: OllamaEmbedder(
            "http://model.test",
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
