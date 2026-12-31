# Runbook: the Docker stack (LOCAL_STACK)

## Start

```bash
cp docker/kb/.env.example docker/kb/.env      # set AEGIS_PG_OWNER_PASSWORD, AEGIS_KB_DB_PASSWORD, AEGIS_KB_JWT_SECRET
make kb-up
docker compose -f docker/kb/docker-compose.yml --env-file docker/kb/.env ps
```

Everything runs on **CPU** (the servers have no GPU). Services: `postgres` (owner `aegis`, app role `aegis_kb`; the image
includes pgvector), `qdrant`, `embed` (TEI serving bge-m3), `migrate` (one-shot), `api` (host port 8010), `worker`. The first
start downloads the model (~2.3 GB into the `hf-cache` volume); `embed` reports `healthy` when it is ready (about a minute
after the download). `api` and `worker` wait for it. Budget about 6 GB of RAM for `embed` (it is capped at `AEGIS_EMBED_MEM`).

`qdrant`, `embed` and `rerank` are Compose profiles: `COMPOSE_PROFILES` in `docker/kb/.env` says which of them start, and
the `AEGIS_KB_*_BACKEND` lines say which parts the service uses. The default (`qdrant,tei`) is the stack described here.
To store vectors in PostgreSQL, use a hosted embedding API or an Ollama you already run, change those lines: recipes in
[docs/guides/choosing-providers.md](../guides/choosing-providers.md). After any change, check it:

```bash
docker compose -f docker/kb/docker-compose.yml --env-file docker/kb/.env exec api aegis-kb doctor
```

**Speed on CPU** (measured on a 12-core laptop): embedding about 0.5 s per chunk, so a 1,000-chunk source takes
roughly 10 minutes the first time; unchanged documents are skipped afterwards. A search embeds one short query
(about 100 ms) and answers in well under a second.

**The reranker is off.** A cross-encoder reranker costs about 1.5-2 s *per passage* on CPU, which is unusable
interactively, so relevance is judged by the dense similarity instead. Calibrate the bar for your corpus:

```bash
make kb-calibrate PRODUCT=$PRODUCT       # prints where to set AEGIS_KB_MIN_DENSE_SCORE (default 0.45)
```

To experiment with the reranker anyway: `AEGIS_KB_RERANK_ENABLED=true` and
adding `rerank` to `COMPOSE_PROFILES` in `.env` and recreating `api` and `worker` (a `--profile` flag makes Compose ignore `COMPOSE_PROFILES`).

## Load knowledge and check it works

```bash
PRODUCT=$(uuidgen)
make kb-load-pack PRODUCT=$PRODUCT                      # runbook + 54 catalog items, then the golden-set evaluation
make kb-smoke PRODUCT=$PRODUCT SECRET=<AEGIS_KB_JWT_SECRET>
```

Your own documents: mount a folder (`AEGIS_KB_KNOWLEDGE_DIR`) and create a `filesystem` source with
`config.root=/data/knowledge/<dir>` and `default_acl_groups`, or upload through the API.
`POST /api/v1/products/{id}/knowledge-sources/{sid}:sync` queues a sync; the worker runs it.

## Everyday operations

| Task | How |
|---|---|
| See what happened to a sync | `GET .../knowledge-sources/{sid}/sync-runs` (counters, error summary) |
| Documents that failed | `GET .../knowledge/documents?status=failed` / `dead`; fix the cause, then `POST .../knowledge-sources/{sid}/dead-letters:retry` (admin) |
| Quarantined documents | `GET .../documents?status=quarantined` (admin). Remove the secret at the source, or `:release` (not for private keys) and sync |
| A source is wrong | `PATCH` (with `If-Match`); changing default ACL/sensitivity re-scopes the documents that inherited it immediately |
| Redaction rules changed | Nothing to do: the fingerprint changes and the next sync re-indexes |
| Logs / metrics / traces | JSON logs with `trace_id` (propagated to TEI); `GET /metrics`; every response has a `traceparent` header |

## Change the embedding model (no downtime)

```bash
# 1. start the new model server (e.g. a second TEI container) and note its URL
# 2. build, evaluate on the golden set, and only then switch
docker compose ... exec api aegis-kb reindex --model Qwen/Qwen3-Embedding-0.6B --dim 1024 --version 2 \
   --embed-url http://embed2:80 --query-template $'Instruct: ...\nQuery: {query}' \
   --golden /packs/ritesync/golden/questions.jsonl --product-id $PRODUCT --activate
# 3. set AEGIS_KB_EMBED_MODEL / _VERSION / _DIM on api and worker, restart them
```

If the new generation misses the gates, the command exits non-zero and does not switch; the old generation keeps serving.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `/readyz` 503, `embedding: down` | TEI still downloading/loading (`docker logs aegis-kb-embed-1`), or out of memory (it is capped: raise `AEGIS_EMBED_MEM`, or use a smaller model) |
| `collection ... holds N-dim vectors` at start | The configured dimension differs from the collection: run the reindex above, do not edit the collection |
| Searches say `insufficient_evidence` for a good question | Check `stats.degraded`; check the caller's groups match the documents' ACL; run `aegis-kb calibrate` and lower `AEGIS_KB_MIN_DENSE_SCORE` only if the report supports it |
| A document never appears | `GET .../documents`: `quarantined` (secrets / no ACL), `dead` (unparseable: scanned PDF?), or its source has no `default_acl_groups` |
| `refusing to delete them` in a run error | The source listed nothing or lost most documents (broken mount?). Fix the source; `allow_mass_delete` only if intended |
| Port already in use | Set `AEGIS_*_PORT` in `docker/kb/.env` |

## Upgrading a stack created before provider selection

Two things changed in `docker/kb`, and a database volume created earlier does not pick them up by itself:

1. **COMPOSE_PROFILES.** Qdrant and the TEI embedder are now profiles. Add `COMPOSE_PROFILES=qdrant,tei` to your `.env` (the
   `.env.example` has it), or `make kb-up` will not start them.
2. **The database image** is now `pgvector/pgvector:0.8.0-pg16` (Debian) instead of `postgres:16-alpine`. Both are PostgreSQL 16,
   but they link different C libraries (glibc, musl), and text indexes built under one can be wrong under the other. The
   knowledge store is rebuildable from its sources, so the safe route is a fresh volume (`make kb-down`, then remove the
   `pgdata` volume, then `make kb-up` and reload the packs). If you must keep the volume, run `REINDEX DATABASE aegis;` as the
   owner after the first start.

Using the `pgvector` vector store on a database created earlier also needs the extension and schema the init script now
creates (it only runs when the volume is first created):

```bash
docker compose -f docker/kb/docker-compose.yml --env-file docker/kb/.env exec postgres   psql -U aegis -d aegis -c "CREATE EXTENSION IF NOT EXISTS vector" -c "CREATE SCHEMA IF NOT EXISTS kb_vectors AUTHORIZATION aegis_kb"
```

## Reset

`docker compose ... down -v` deletes all volumes (database, vectors, model cache, archived raw files).
