# Knowledge service architecture (aegis-kb)

Implements TRD §8.2 (knowledge pipeline), §10 (RAG), §11 (vector store), §13.3 (resilience) and the knowledge parts
of §14 and §15. Decisions are in [docs/adr](../adr/); operations are in [the runbook](../runbooks/local-stack.md).

## 1. Ingestion

```
connector ─ list ─► skip? ─ fetch ─► raw ─► parse ─► redact ─► quarantine? ─► chunk ─► embed ─► upsert ─► supersede
   │              (revision +              │                       │                        (cache)   │         │
   │              fingerprint)       parse error → dead            └ removes older chunks           deterministic   delete chunks
   └ push API (upload, records) · signed webhook · CLI                                                chunk ids      of older versions
```

| Stage | Module | Behaviour |
|---|---|---|
| Sources | `sources/` | `list_documents(cursor)` / `fetch(ref)`. Filesystem (allowed roots only, symlinks cannot escape) and git (local clone; `ls-tree`/`cat-file` only; blob sha = revision). Push: upload, structured records. |
| Skip | `ingest/sync.py` | A document whose source revision and pipeline fingerprint match is not even fetched. The fingerprint covers redaction rules, chunker, parser, sparse encoder, embedding model and version, chunk sizes. |
| Parse | `parsing/` | PDF (layout-aware: headings by font size, ruled tables kept whole, running headers/footers dropped), DOCX, HTML, Markdown (+front matter whitelist), LaTeX, code, Jira (REST + ADF), fix / incident / catalog / log-template records (Pydantic models, JSON Schemas generated). |
| Redact | `redaction/` | See ADR 0003. Findings counted per kind; metric `aegis_kb_redactions_total`. |
| Chunk | `chunking/` | 400–800 tokens including a 15% overlap, heading path prepended, tables and code never cut unless oversized (then header/fence repeated), tiny tails merged, one chunk per record / per function-or-class. Property tests hold the limits for arbitrary documents. |
| Embed | `embedding/` | TEI, 64 per request, ingestion yields to interactive queries, retries with backoff, circuit breaker (5 failures/60 s opens 30 s), dimension and norm checks, content-hash cache in PostgreSQL. |
| Index | `vectorstore/` | Idempotent upsert by deterministic chunk id, then `delete_stale` by document version. ACL-only changes use `set_acl` (no re-embedding). |
| Record | `db/` | Document status: `indexed`, `quarantined`, `failed` (retried next sync), `dead` (max attempts or unparseable), `deleted` (tombstone). Infrastructure outages do **not** consume a document's retries and abort the run after 3 consecutive failures. |

Safety nets in the sync: a complete listing that is empty, or that drops more than half of the indexed documents, is
refused (`allow_mass_delete` opts in); one run per source at a time (queue index and advisory lock).

## 2. Retrieval (`retrieval/`)

1. **Scope**: product, caller groups, sensitivity ceiling (and optional doc type / component / entity / recency). No
   product access or no groups → nothing is searched, `insufficient_evidence` (and an audit event).
2. **Rewrite**: incident context (rule, entity, component, error template) and the product vocabulary; no model call.
3. **Hybrid**: dense top 50 (HNSW, `ef_search` 100) and BM25 keyword top 50, concurrently, same filters.
4. **Fuse**: reciprocal rank fusion, k = 60, up to 60 candidates.
5. **Rerank (optional, off by default on CPU)**: cross-encoder; then top 8 (Ask Aegis) or 12 (fix suggestion); at
   most 3 chunks per document; token budget.
6. **Judge**: fewer than 2 passages above the relevance bar (reranker score, or with no reranker the dense similarity
   `min_dense_score`, calibrated with `aegis-kb calibrate`) → `insufficient_evidence=true`, no passages (callers must say so).
7. **Degrade, never fail**: embedding down → keyword + rerank; reranker down → vector similarity bar; both down → no
   claims. Reported in `stats.degraded` (BR-AI-09). Every response carries the W3C trace id.

Similar incidents (TRD 10.5): exact keys (rule, log template, entity, component) select candidates; the redacted error
text is embedded and matched against fix history; score = 0.6 × key matches + 0.4 × vector similarity, with reasons.

## 3. Data

| Where | What |
|---|---|
| Vector store (`kb_chunks` alias → `kb_chunks__<model>_v<n>`) | dense float16 + sparse vectors; payload: product, source, document, ACL groups, sensitivity, doc type, components, entities, heading path, content (redacted), version, embed model/version, redaction version, `extra` keys (rule id, log template id, ...). Tenant index on `product_id`. |
| PostgreSQL `ai.*` | `kb_source`, `kb_document`, `kb_sync_run`, `kb_embedding_cache`, `kb_idempotency` (RLS on the first three). |
| Object store `raw/<product>/<aa>/<sha256>` | archived source files, content-addressed. |

## 4. API (`/api/v1`, OpenAPI in `schemas/openapi/kb.json`)

Sources (`POST/GET/PATCH/DELETE`, `If-Match` on edits), `:sync` (202, `Idempotency-Key`, coalesced), runs, upload and
records (push, `Idempotency-Key`), documents (list, get, delete, `:release`), `dead-letters:retry`, `search`,
`similar-incidents`, `stats`, signed webhook `/hooks/kb/{product}/{source}`, `/healthz`, `/readyz`, `/metrics`.
Errors are RFC 9457 `application/problem+json` with stable codes. Authentication is a short-lived service token from
`aegis-api` carrying the verified product ids, groups, sensitivity ceiling and scopes (`kb.read`, `kb.write`, `kb.admin`);
the service never reads identity from a request body.

## 5. Evaluation and model migration

`aegis-kb eval` (Recall@10, MRR@10, similar-fix hit@5, refusal of unanswerable questions, gates from TRD §10.6) and
`aegis-kb reindex` (build a new generation with another model/dimension, evaluate it unactivated, flip the alias
atomically, drop the old one). Faithfulness and citation precision judge generated answers and belong to the AI agent's
evaluation in Langfuse.

## 6. How it connects

| Neighbour | Contract |
|---|---|
| `aegis-ai` (LangGraph `retrieve` node, MCP tools) | `POST .../knowledge/search` and `.../similar-incidents` with the user's token; honour `insufficient_evidence`; cite `citation_id`s. |
| `aegis-api` (console, RBAC) | mints the service token; calls sources/documents endpoints; shows quarantine and dead letters to admins. |
| Resolution workflow (TRD §6.3) | pushes a `fix` record when an incident resolves (`POST .../knowledge/records`); `domain.events` consumption can replace the push later. |
| Temporal (TRD §7) | replaces the PostgreSQL worker; `sync_source` is the activity (ADR 0005). |
| Audit ledger | audit events go through an `AuditSink` (logs now); wire the ledger by implementing the sink. |
| OPA | authorisation is currently scope + product + group checks in code; the same decisions move to OPA bundles when available. |

## 7. Deviations from the TRD (deliberate)

* Qdrant instead of pgvector for now (ADR 0001); BM25 sparse vectors instead of `tsvector`.
* A PostgreSQL worker instead of Temporal (ADR 0005); no Kafka topics (`kb.ingest`) yet: sources are polled or pushed.
* Git documents use `external_ref = path` and `version = commit`, not `path@sha`, so a changed file supersedes its
  previous version instead of creating a new document.
* Document ids are deterministic UUIDv5 (rebuildable index), other keys UUIDv7.
* PDF diagrams are images: their text is not extracted (no OCR). Scanned PDFs are rejected with a clear error.
* Confluence, SharePoint and Jira *pull* connectors are not included; Jira issues can be pushed as records.
