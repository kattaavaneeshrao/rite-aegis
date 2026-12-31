"""The Gemini embedder against a mock that speaks the ``batchEmbedContents`` dialect.

The shape checks the request the way Google's API would (path, key header, one ``models/...`` per request, one text
per ``content``, the task type and dimensionality) and answers in the documented shape
(``{"embeddings": [{"values": [...]}]}``).
"""

from __future__ import annotations

import json

import httpx

from aegis_kb.embedding.gemini import GeminiEmbedder
from tests.contract.cases.base import EMBEDDER_CASES, EmbedderCase, MockServer, nosleep

KEY = "AIza-test-key"
MODEL = "gemini-embedding-001"


def _texts(body: dict[str, object]) -> list[str]:
    requests = body["requests"]
    assert isinstance(requests, list)
    texts: list[str] = []
    for r in requests:
        assert r["model"] == f"models/{MODEL}"
        parts = r["content"]["parts"]
        assert len(parts) == 1
        texts.append(parts[0]["text"])
    return texts


def _gemini_shape(req: httpx.Request, server: MockServer) -> httpx.Response:
    assert req.url.path == f"/v1beta/models/{MODEL}:batchEmbedContents"
    assert req.headers["x-goog-api-key"] == KEY and "authorization" not in req.headers
    assert "key" not in req.url.params  # the key is never put in the URL, where proxies log it
    body = json.loads(req.content)
    texts = _texts(body)
    for r in body["requests"]:
        assert r["taskType"] in ("RETRIEVAL_DOCUMENT", "RETRIEVAL_QUERY")
        assert (
            r.get("outputDimensionality", server.dim) == server.dim
        )  # asked for only when EMBED_DIM is known
    server.texts_seen.extend(texts)
    server.batch_sizes.append(len(texts))
    return httpx.Response(200, json={"embeddings": [{"values": server.vec(t)} for t in texts]})


EMBEDDER_CASES.append(
    EmbedderCase(
        id="gemini",
        shape=_gemini_shape,
        build=lambda s, dim, batch, tmpl: GeminiEmbedder(
            "http://model.test/v1beta",
            api_key=KEY,
            model=MODEL,
            version=1,
            dim=dim,
            batch_size=batch,
            query_template=tmpl,
            client=s.client("http://model.test/v1beta"),
            sleep=nosleep,
        ),
        texts_of=lambda r: _texts(json.loads(r.content)),
        mode_of=lambda r: json.loads(r.content)["requests"][0]["taskType"],
        queries_differ_from_documents=True,
    )
)
