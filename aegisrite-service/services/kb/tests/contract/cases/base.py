"""Building blocks for the provider contract suites.

A *case* describes one provider to the shared suites in ``test_embedder_contract.py`` and
``test_reranker_contract.py``. Each provider adds its own module in this package (``embedder_openai.py``,
``reranker_cohere.py`` ...) that appends cases to ``EMBEDDER_CASES`` / ``RERANKER_CASES``; nothing else needs to
change, and the suites then hold the new provider to the same behaviour as every other one.

The suites never use a real network. A :class:`MockServer` stands in for the model server: a provider's case
supplies a ``shape`` function that reads the provider's own request format and answers in its response format,
using the server's deterministic vectors/scores. So a provider's request and response parsing is exercised for
real, while ordering, retries, error mapping and dimension handling are checked identically for all of them.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx

from aegis_kb.embedding import FakeEmbedder
from aegis_kb.embedding.base import Embedder, Reranker
from aegis_kb.embedding.sparse import tokenize

Shape = Callable[[httpx.Request, "MockServer"], httpx.Response]


async def nosleep(_: float) -> None:
    return None


@dataclass
class MockServer:
    """A scriptable fake model server.

    ``shape`` turns a request into the provider's response. ``failures`` is a queue of HTTP statuses returned for
    the next calls before it answers normally (503 then success proves a retry; 400 proves a bad request is not
    retried). ``wrong_dim`` makes vectors one element too long. ``texts_seen`` collects every input text the
    server received, in request order, so a test can check batching and the query template.
    """

    shape: Shape
    dim: int = 16
    failures: list[int] = field(default_factory=list)
    wrong_dim: bool = False
    calls: list[httpx.Request] = field(default_factory=list)
    texts_seen: list[str] = field(default_factory=list)
    batch_sizes: list[int] = field(default_factory=list)
    _fake: FakeEmbedder | None = None

    def vec(self, text: str) -> list[float]:
        """The deterministic vector this server returns for ``text`` (length ``dim``, or ``dim + 1`` if wrong)."""
        if self._fake is None:
            self._fake = FakeEmbedder(dim=self.dim)
        v = self._fake._vec(text)
        return [*v, 0.5] if self.wrong_dim else v

    def score(self, query: str, text: str) -> float:
        """The deterministic relevance this server returns: the share of the query's terms found in the text."""
        q = set(tokenize(query))
        return len(q & set(tokenize(text))) / len(q) if q else 0.0

    async def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if self.failures:
            return httpx.Response(self.failures.pop(0), json={"error": "scripted failure"})
        return self.shape(request, self)

    def client(self, base_url: str = "http://model.test") -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=base_url, transport=httpx.MockTransport(self.handler))


@dataclass
class EmbedderCase:
    """``build(server, dim, batch_size, query_template)`` returns the provider's embedder wired to ``server``
    through ``client=server.client()`` and ``sleep=nosleep``. ``dim`` may be 0 (learn it from the response)."""

    id: str
    shape: Shape
    build: Callable[[MockServer, int, int, str], Embedder]
    # The input texts of one request, extracted from the provider's request body (to check batching and templates).
    texts_of: Callable[[httpx.Request], list[str]]
    # Providers with separate document/query modes (Cohere, Voyage) expose which mode a request used.
    mode_of: Callable[[httpx.Request], str | None] = lambda _r: None
    queries_differ_from_documents: bool = False


@dataclass
class RerankerCase:
    """``build(server, batch_size)`` returns the provider's reranker wired to ``server``."""

    id: str
    shape: Shape
    build: Callable[[MockServer, int], Reranker]
    texts_of: Callable[[httpx.Request], list[str]]
    # Whether the provider retries a transient failure (TEI and the hosted rerankers do not: search degrades
    # gracefully without a reranker and a retry doubles the user's wait).
    retries_transient: bool = False


EMBEDDER_CASES: list[EmbedderCase] = []
RERANKER_CASES: list[RerankerCase] = []


def unit_norm(v: list[float]) -> bool:
    return math.isclose(sum(x * x for x in v), 1.0, rel_tol=1e-6)


__all__ = [
    "EMBEDDER_CASES",
    "RERANKER_CASES",
    "EmbedderCase",
    "MockServer",
    "RerankerCase",
    "Shape",
    "nosleep",
    "unit_norm",
]
