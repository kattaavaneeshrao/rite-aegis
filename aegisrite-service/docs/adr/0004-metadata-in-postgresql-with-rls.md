# ADR 0004: Knowledge metadata in PostgreSQL with row-level security

Status: accepted (2026-10-11) · Relates to: TRD §11.2, §14, §16.2

## Decision
Sources, documents (hashes, ACLs, status, tombstones, retry counters), sync runs, the embedding cache and idempotency
keys live in schema `ai` of the Aegis PostgreSQL database. Chunks and vectors do not (Qdrant today).

* The service connects as `aegis_kb`: not the owner, no `BYPASSRLS`. Migrations run as the owner.
* Every transaction on product-owned tables first sets `aegis.product_ids` (transaction-local); policies compare
  `product_id` to it, so a missing setting means no rows. Tested with raw SQL, bypassing the repository.
* The only cross-product operations are two `SECURITY DEFINER` functions (claim a queued run, requeue stale runs).
* Alembic migrations are hand-written (policies, grants, functions) and a test proves they match the table definitions.
* Document ids are deterministic (`uuid5(source_id, external_ref)`), so the index can be rebuilt from the sources and
  replays are idempotent; mutable aggregates use UUIDv7.

## Consequences
Product isolation has two independent walls (application filter and database policy) for metadata. The vector store
relies on the mandatory filter until pgvector arrives (ADR 0001).
