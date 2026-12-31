# ADR 0006: Every swappable part is a provider chosen by name from the environment

Status: accepted (2026-10-14) · Relates to: ADR 0001, ADR 0002, TRD §3, §10.2, §11, §13

## Context
The service was written for one stack: TEI for embeddings and reranking, Qdrant for vectors, S3-compatible storage,
PostgreSQL for metadata. The choices were already behind interfaces (`Embedder`, `Reranker`, `VectorStore`, `ObjectStore`,
`MetadataRepo`), but which implementation ran was decided in `build_services` by `if` branches and by `Literal["tei", "fake"]`
types in `Settings`. Supporting another model server or database meant editing the core, and the next application that wants
this pipeline (the TRD expects several: Ask Aegis, fix suggestions, other products) would have had to fork it.

## Decision
Make each part a **provider** looked up by name in a registry (`aegis_kb.providers`):

* One setting per kind (`EMBED_BACKEND`, `RERANK_BACKEND`, `VECTOR_BACKEND`, `OBJECT_BACKEND`, `METADATA_BACKEND`).
* A provider is a factory `(settings, ctx)`. Built-ins are registered with string targets, so selecting one imports nothing
  else; optional dependencies (`sentence-transformers`) are declared and checked before use.
* A name resolves to a built-in, an entry point (`aegis_kb.<kind>s`), a module named in `AEGIS_KB_PLUGINS`, or a dotted path
  `package.module:Name`. Nothing has to be added to this repository to add a provider.
* Settings stay typed and validated: an unknown name fails at start-up and lists the valid ones; in-memory and fake parts
  are refused outside `local`/`dev`; each provider names the variable it needs when it is missing.
* Provider-specific knobs go in JSON (`EMBED_OPTIONS`, `RERANK_OPTIONS`, `VECTOR_OPTIONS`) instead of a new `Settings`
  field per vendor. Keys starting with `_` steer the provider and are never sent to the server.
* `EMBED_DIM` is optional: unset (or `0`), the service asks the model once and every other part uses the answer (the `tei` provider keeps its 1024 default). A value
  that disagrees with the model stops start-up with both numbers.
* Network providers share one client (`ModelHttp`: retries, circuit breaker, trace propagation) and one embedder base
  (`BatchingEmbedder`: batching, interactive-over-ingest priority, query template, dimension check, normalisation), so they
  all behave the same under load and a new one only describes its request and response.
* The environment prefix is configurable (`KB_ENV_PREFIX`) so an embedding application can use its own names.

## How a provider is held to the contract
Every embedder and reranker runs the same suites (`tests/contract/test_embedder_contract.py`,
`test_reranker_contract.py`) through a scripted fake server: ordering across batches, query template, dimension handling,
retries, error mapping, circuit breaker. Every vector store runs `test_vectorstore_contract.py`. A new provider adds one case
module; it does not write its own tests for these behaviours. `aegis-kb doctor` then checks the real configured parts: size,
a semantic sanity check, reachability.

## Consequences
* Moving between providers is a configuration change plus `aegis-kb reindex` (which is provider-neutral); no code changes.
* The provider surface is now an API: registry names, the factory signature and the `_` option keys are stable and
  documented in `docs/guides/`. Renaming a built-in is a breaking change.
* A dotted-path provider is accepted whatever its name, so it also bypasses the refusal of in-memory parts outside `local`/`dev`: that refusal protects against a mistake, not against an operator. A plugin runs in the service process with the service's credentials. `AEGIS_KB_PLUGINS` and dotted paths are therefore
  operator configuration, never something a request can influence.
* Providers disagree on scores (cosine vs. inner product vs. API-specific rerank scores). The relevance bar
  (`MIN_DENSE_SCORE`, `MIN_RERANK_SCORE`) must be re-calibrated (`aegis-kb calibrate`) when a model or reranker changes.
* More providers than we can test against the real service in CI: the HTTP providers are verified against their documented
  request and response shapes, and the ones we can run (TEI, pgvector, Qdrant, MinIO) against the real thing. A provider
  whose live behaviour has not been exercised is marked as such in `docs/guides/choosing-providers.md`.
