# ADR 0001: Qdrant first, pgvector next, behind one interface

Status: accepted (2026-10-11); step 1 of the cut-over plan done 2026-10-14 (`PgVectorStore`, selected with
`AEGIS_KB_VECTOR_BACKEND=pgvector`, see ADR 0006) · Deciders: knowledge-service team · Relates to: TRD §3, §11, §21.3

## Context
The TRD chooses pgvector inside PostgreSQL (`halfvec(1024)`, HNSW, full-text for the keyword half) and names Qdrant as the
fallback (§11.5). For now everything must run in Docker and the PostgreSQL platform (Patroni, `pg_partman`, `pgaudit`)
is not there yet. The team decided to start on another vector database and move to pgvector afterwards.

## Decision
Use **Qdrant** (v1.19, float16 dense + BM25 sparse vectors, tenant index on `product_id`) behind a `VectorStore`
interface (`vectorstore/base.py`). Metadata (sources, documents, runs, cache) already lives in plain PostgreSQL, so the
later move adds a `PgVectorStore`; nothing else changes.

* The security filter (`SearchFilter`) cannot be built without a product and ACL groups, and is applied before ranking.
* The contract suite (`tests/contract/test_vectorstore_contract.py`) runs against every backend, including product
  isolation, ACL, sensitivity, supersede, ACL-only updates and generation switching.
* Embedding dimension (1024), `embed_model`/`embed_version` and chunk ids are identical in both stores from day one.

## Consequences
* No row-level security in Qdrant: isolation is enforced by the mandatory filter and proven by tests (including a
  property test over random corpora). pgvector later adds RLS as a second wall.
* Qdrant has no multi-statement transactions: a document's chunks have deterministic ids, are overwritten in place and
  stale ones deleted straight after. A reader may briefly see old and new chunks of one document; pgvector makes it atomic.
* Keyword ranking is BM25 over hashed terms with IDF applied by Qdrant, not `ts_rank_cd`: scores differ between stores,
  so the golden set must be re-run at cut-over.

## Cut-over to pgvector (the plan)
1. Implement `PgVectorStore` (`kb_chunk` as in TRD §11.1) and run the contract suite on it. **Done**: it passes the whole
   contract; it differs from the TRD sketch by using one table per model generation (so a model change is an atomic switch)
   and by not yet having row-level security or partitions (see docs/guides/choosing-providers.md).
2. Dual-write (pipeline writes to both), backfill with `aegis-kb reindex`-style `scan` + upsert.
3. Run the golden set on both; switch reads when pgvector meets the gates; remove Qdrant.
