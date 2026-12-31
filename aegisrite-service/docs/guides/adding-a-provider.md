# Adding a provider: another model server, vector database or storage

If the part you need is not in [the list](choosing-providers.md), add it without touching this repository. A provider is a
function (or a class with one method) that builds the part from the settings. Once registered it is selected by name from
`.env` like the built-in ones, and `aegis-kb providers` and `aegis-kb doctor` know about it.

## The five kinds

| Kind | You implement | Interface |
|---|---|---|
| `embedder` | `embed(texts)`, `embed_query(query)`, `model`, `version`, `dim` | `aegis_kb.embedding.base.Embedder` |
| `reranker` | `rerank(query, texts)` returning one score in 0..1 per text, in input order | `aegis_kb.embedding.base.Reranker` |
| `vector_store` | upsert, filtered dense and sparse search, delete, ACL change, generations | `aegis_kb.vectorstore.base.VectorStore` |
| `object_store` | `put`, `get`, `exists`, `delete`, `health` | `aegis_kb.storage.ObjectStore` |
| `metadata_repo` | the repository of sources, documents and sync runs | `aegis_kb.db.repo.MetadataRepo` |

Add `async health() -> bool` to any of them: readiness (`/readyz`) and `aegis-kb doctor` call it.

## 1. Write the factory

A factory takes `(settings, ctx)` and returns the part (it may be `async`). Read only the settings you need and say which
one is missing:

```python
# acme_kb/milvus.py
from aegis_kb import providers
from aegis_kb.config import Settings
from aegis_kb.errors import ProviderError


@providers.provider(
    "vector_store",
    "milvus",
    summary="Milvus (dense + sparse)",
    settings=("VECTOR_OPTIONS",),          # shown by `aegis-kb providers`
    requires=("pymilvus",),                # checked before the factory runs
    extra="milvus",                        # the pip extra to suggest
)
async def make_store(settings: Settings, ctx: providers.BuildContext) -> "MilvusStore":
    uri = settings.vector_options.get("uri")
    if not uri:
        raise ProviderError('set AEGIS_KB_VECTOR_OPTIONS to {"uri": "http://milvus:19530"}')
    store = MilvusStore(uri, dim=settings.embed_dim, model=settings.embed_model, version=settings.embed_version)
    ctx.on_close(store.aclose)             # cleanup runs in reverse order, also when start-up fails half way
    return store
```

`settings.embed_dim` is already resolved when a vector store is built (the model has been asked once if it was `0`).
`ctx.shared` carries resources built earlier, for example `ctx.shared["pg_engine"]`, the metadata repository's PostgreSQL
pool. `ctx.prepare` is true when the service should create what is missing (collections, tables, buckets).

Settings that are not in `Settings` go in the JSON options of the kind: `AEGIS_KB_VECTOR_OPTIONS`, `AEGIS_KB_EMBED_OPTIONS`,
`AEGIS_KB_RERANK_OPTIONS`. Use a leading underscore for instructions to your provider that must not reach a server.

## 2. Make it findable

Pick one:

**A. A package with an entry point.** Install the package next to the service; nothing else is needed.

```toml
# pyproject.toml of acme-kb
[project.entry-points."aegis_kb.vector_stores"]
milvus = "acme_kb.milvus:make_store"
```

The groups are `aegis_kb.embedders`, `aegis_kb.rerankers`, `aegis_kb.vector_stores`, `aegis_kb.object_stores` and
`aegis_kb.metadata_repos`.

**B. A module named in the environment.** The module registers its providers when imported (the decorator above does it):

```bash
AEGIS_KB_PLUGINS=acme_kb.milvus,acme_kb.other      # comma-separated
AEGIS_KB_VECTOR_BACKEND=milvus
```

**C. A dotted path, with no registration at all.** The class needs a `from_settings(settings, ctx)` class method, or point at
a function:

```bash
AEGIS_KB_VECTOR_BACKEND=acme_kb.milvus:make_store
```

Built-in names cannot be replaced by accident: registering `qdrant` again is an error.

## 3. Hold it to the contract

The shared suites are what make a part interchangeable. Run them against yours before you rely on it.

**Vector store:** `tests/contract/test_vectorstore_contract.py` defines what every store must do: filters applied before
ranking, no unfiltered search, idempotent upsert, ACL changes without re-embedding, generations. Add your store as one more
parameter of its `store` fixture, with an integration test that starts the real database
(`tests/integration/test_qdrant_store.py` and `test_pgvector_store.py` are the pattern).

**Embedder and reranker:** add one module to `tests/contract/cases/` that appends a case. It says how to build your client
against a scripted fake server and how to read your provider's request, and the shared suite then checks ordering across
batches, the query template, dimension handling, retries, error mapping and the circuit breaker:

```python
# tests/contract/cases/embedder_acme.py
import json

import httpx

from tests.contract.cases.base import EMBEDDER_CASES, EmbedderCase, MockServer, nosleep


def shape(req: httpx.Request, server: MockServer) -> httpx.Response:
    texts = json.loads(req.content)["texts"]                       # your provider's real request
    server.texts_seen.extend(texts)
    server.batch_sizes.append(len(texts))
    return httpx.Response(200, json={"vectors": [server.vec(t) for t in texts]})   # and its real response


EMBEDDER_CASES.append(
    EmbedderCase(
        id="acme",
        shape=shape,
        build=lambda s, dim, batch, tmpl: AcmeEmbedder(
            "http://model.test", model="m", version=1, dim=dim, batch_size=batch,
            query_template=tmpl, client=s.client(), sleep=nosleep,
        ),
        texts_of=lambda r: json.loads(r.content)["texts"],
    )
)
```

## Writing a network embedder or reranker

Do not write the retry loop yourself. Two classes carry the behaviour the TRD requires of every model client:

* `aegis_kb.embedding.http.ModelHttp`: retries with backoff and jitter on 408, 424, 429 and 5xx; hands a 413 back so
  you can split the batch; raises at once on any other 4xx without counting it against the circuit breaker; opens a
  circuit after repeated failures; forwards the trace id.
* `aegis_kb.embedding.batching.BatchingEmbedder`: batches, runs ingestion below interactive queries, applies the query
  template, checks every vector's size, normalises to unit length, and learns the dimension when `dim` is `0`. You
  implement `_call(batch, *, is_query)` and finish with `self._finish(vectors, len(batch))`.

`aegis_kb/embedding/openai.py` is the shortest complete example.

## Checklist

* The factory names the setting it needs when it is missing, and never puts a secret in a message or a log.
* A provider that needs a heavy dependency declares `requires` and `extra`; the dependency is imported inside the factory.
* `health()` answers quickly and does not create anything.
* The contract suite passes unchanged, and an integration test ran against the real service.
* `aegis-kb doctor` reports `OK` for it.
