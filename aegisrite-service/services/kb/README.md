# aegis-kb: a reusable knowledge-ingestion and retrieval service

Turn documents (runbooks, manuals, code, tickets, fix records, uploads) into searchable, access-controlled knowledge, and
retrieve cited passages for a question: the **ingestion and retrieval half of a RAG system**, ready to drop into any
application. It parses, redacts secrets and personal data, chunks, embeds and indexes; and it answers hybrid
(vector + keyword) searches under the caller's permissions, or says honestly that it has insufficient evidence.

It was written for Aegis (see the [root README](../../README.md)) but knows nothing about Aegis. **Which embedding model,
reranker, vector database and file storage it uses is configuration, not code**: you choose them by name in a `.env` file and
the same code runs on a laptop, on a VM, in Docker or on Kubernetes.

```
 sources                                                          consumers
 (runbooks, manuals, code,    parse    redact    chunk    embed + index           your application,
  Jira, fix history,    ───►  PDF,  ─► secrets ─► by   ─►  any embedding model ─►   your AI agent,
  catalogs, uploads)          DOCX…    PII, keys  type     any vector database      a search screen
                                       ↓                    + PostgreSQL metadata
                                   quarantine
```

* **Ingest.** Filesystem and git sources are pulled; uploads, structured records and signed webhooks are pushed. Unchanged
  content is skipped, ACL-only changes never re-embed, vanished documents are tombstoned, one failure never blocks the rest.
* **Redact before anything is stored.** Secrets, keys, cards, IBANs, national IDs, emails, phones, IPs, plus per-product
  patterns. Heavily sensitive documents are quarantined; private keys always.
* **Retrieve.** Product, access group and sensitivity filters are applied *before* ranking (there is no unfiltered search),
  then dense and keyword results are fused, optionally reranked, and returned as cited passages, or "insufficient evidence".
* **Evaluate.** Recall@10, MRR@10 and refusal behaviour against your own golden questions, with release gates.
* **Migrate** the embedding model or the vector database without downtime and without re-reading your sources.

## Contents

1. [Ways to run it](#1-ways-to-run-it) · 2. [Try it in a minute](#2-try-it-in-a-minute-no-infrastructure) ·
3. [Configure it](#3-configure-it) · 4. [Run it](#4-run-it-each-way-step-by-step) · 5. [Use it](#5-use-it) ·
6. [Operate it](#6-operate-it) · 7. [What it works with](#7-what-it-works-with) · 8. [Develop and test](#8-develop-and-test) ·
9. [Troubleshooting](#9-troubleshooting) · 10. [Repository layout](#10-repository-layout) · 11. [Status](#11-status)

---

## 1. Ways to run it

Docker is one option, not a requirement. Pick the way that fits where it will live; the configuration is identical.

| # | Way | You need | Best for | Verified here |
|---|---|---|---|---|
| 1 | [In memory, one command](#2-try-it-in-a-minute-no-infrastructure) | Python 3.12 and [uv](https://docs.astral.sh/uv/) | a first look, tests, demos (nothing is saved) | yes (run by a test) |
| 2 | [Docker Compose, the whole stack](#way-2-docker-compose-the-whole-stack) | Docker | local development, small deployments | yes |
| 3 | [One container (`docker run`)](#way-3-one-container-against-services-you-already-have) | Docker, plus PostgreSQL, a model and a vector store you already run | production with managed services | yes |
| 4 | [From source with uv](#way-4-from-source-with-uv-no-docker-for-the-service) | Python 3.12, uv, PostgreSQL | development, VMs | yes (Windows; the same code runs on Linux and macOS) |
| 5 | [Installed package (wheel / pip)](#way-5-installed-package-a-wheel-or-pip) | Python 3.12, PostgreSQL | VMs, air-gapped hosts, no Docker, no uv | yes |
| 6 | [As a Python library](#way-6-as-a-python-library-inside-your-application) | your application's Python | embed it in-process, no HTTP | yes (run by a test) |
| 7 | [systemd services](#way-7-systemd-on-a-linux-vm-or-bare-metal) | a Linux host | bare metal, VMs | the service is verified; the unit files are not run under systemd |
| 8 | [Kubernetes](#way-8-kubernetes) | a cluster | production at scale | the image is verified; the manifest is not applied to a cluster |
| 9 | [A Windows service](#way-9-a-windows-service) | Windows Server | Windows-only estates | the service runs natively; the service wrapper is not verified |

**What every way needs underneath.** The service keeps its *metadata* (sources, documents, sync history, an embedding cache)
in **PostgreSQL**, so ways 2 to 9 need a PostgreSQL (tested on 16). Way 1 and way 6 can use an in-memory stand-in for trials.
Beyond that you choose a *vector store*, an *embedding model* and *file storage*: see [what it works with](#7-what-it-works-with).
A setup with no containers at all is perfectly possible: an existing PostgreSQL with pgvector, a hosted embedding API
(or Ollama / a local model), and the service installed from a wheel (way 5) or run from source (way 4).

---

## 2. Try it in a minute (no infrastructure)

Everything in memory, with a fake embedder (hashed words: it proves the wiring, not the semantic quality).

```bash
cd services/kb
uv sync --python 3.12
```

macOS and Linux:

```bash
export AEGIS_KB_ENV=local AEGIS_KB_AUTH_DISABLED=true \
       AEGIS_KB_METADATA_BACKEND=memory AEGIS_KB_VECTOR_BACKEND=memory AEGIS_KB_OBJECT_BACKEND=memory \
       AEGIS_KB_EMBED_BACKEND=fake AEGIS_KB_EMBED_DIM=64
```

Windows PowerShell:

```powershell
$env:AEGIS_KB_ENV="local"; $env:AEGIS_KB_AUTH_DISABLED="true"
$env:AEGIS_KB_METADATA_BACKEND="memory"; $env:AEGIS_KB_VECTOR_BACKEND="memory"; $env:AEGIS_KB_OBJECT_BACKEND="memory"
$env:AEGIS_KB_EMBED_BACKEND="fake"; $env:AEGIS_KB_EMBED_DIM="64"
```

Then either run the example (ingest a runbook, search it, show that a caller outside the ACL sees nothing):

```bash
uv run python examples/library_quickstart.py
```

or start the API and open <http://localhost:8000/docs>:

```bash
uv run aegis-kb serve
```

With `AEGIS_KB_AUTH_DISABLED=true` there are no tokens, but a caller still names the product it acts on and the groups it
belongs to in headers: `X-Dev-Product-Ids: <a UUID you choose>` and, optionally, `X-Dev-Groups: ops`. Without
`X-Dev-Product-Ids` every call is `403 no access to this product`. For example:

```bash
P=$(python -c "import uuid; print(uuid.uuid4())")
curl -s -X POST localhost:8000/api/v1/products/$P/knowledge/documents -H "X-Dev-Product-Ids: $P" -H "X-Dev-Groups: ops" \
     -H "Idempotency-Key: $(python -c 'import uuid; print(uuid.uuid4())')" -F file=@README.md -F acl_groups=ops
curl -s -X POST localhost:8000/api/v1/products/$P/knowledge/search -H "X-Dev-Product-Ids: $P" -H "X-Dev-Groups: ops" \
     -H "Content-Type: application/json" -d '{"query": "how do I run it", "include_low_relevance": true}'
```

---

## 3. Configure it

**Everything is an environment variable** named `AEGIS_KB_` plus the setting in capitals. Put them in the real environment, in a
`.env` file in the directory the process starts in, or in the `environment:` of a container or unit. Nothing is baked in.

```bash
aegis-kb providers        # every choice for each part, which is selected, and the variables that configure it
aegis-kb settings-check   # the effective configuration, secrets masked; fails on an invalid value
aegis-kb doctor           # checks each part on its own: reachable, right vector size, a sanity check of the model
```

### The five choices

| Part | Variable | Choose from |
|---|---|---|
| Embedding model | `AEGIS_KB_EMBED_BACKEND` | `tei` `openai` (any OpenAI-compatible API) `ollama` `cohere` `gemini` `bedrock` `local` |
| Reranker (optional) | `AEGIS_KB_RERANK_BACKEND` | `tei` `cohere` `jina` `voyage` `http` (any endpoint) `bedrock` `local` `none` |
| Vector database | `AEGIS_KB_VECTOR_BACKEND` | `qdrant` `pgvector` `elasticsearch` `opensearch` |
| Raw-document storage | `AEGIS_KB_OBJECT_BACKEND` | `local` (a directory) `s3` (AWS S3, MinIO, any S3-compatible store) |
| Metadata | `AEGIS_KB_METADATA_BACKEND` | `pg` (PostgreSQL) |

(`memory` and `fake` exist for tests and trials and are refused when `AEGIS_KB_ENV` is `staging` or `prod`.) Your own provider
is a name too: see [adding a provider](../../docs/guides/adding-a-provider.md).

### Three complete examples

**A. A managed setup: PostgreSQL with pgvector and a hosted embedding API. No model server, no vector-database server.**

```bash
AEGIS_KB_ENV=prod
AEGIS_KB_JWT_SECRET=<a long random string: openssl rand -hex 32>
AEGIS_KB_DATABASE_URL=postgresql+asyncpg://aegis_kb:<password>@db.internal:5432/aegis
AEGIS_KB_MIGRATION_DATABASE_URL=postgresql+asyncpg://aegis:<owner password>@db.internal:5432/aegis   # only for `aegis-kb migrate`
AEGIS_KB_VECTOR_BACKEND=pgvector
AEGIS_KB_PGVECTOR_SCHEMA=kb_vectors      # a DBA creates it and the vector extension once (see the provider guide)
AEGIS_KB_EMBED_BACKEND=openai
AEGIS_KB_EMBED_URL=https://api.openai.com/v1
AEGIS_KB_EMBED_API_KEY=<key>
AEGIS_KB_EMBED_MODEL=text-embedding-3-small      # EMBED_DIM is detected: leave it out
AEGIS_KB_OBJECT_BACKEND=s3
AEGIS_KB_S3_BUCKET=knowledge-raw
```

(Examples A and B are complete for the settings they show; every other setting has a default.)

**B. Fully self-hosted, one machine: Ollama for embeddings, pgvector for vectors.**

```bash
AEGIS_KB_ENV=prod
AEGIS_KB_JWT_SECRET=<secret>
AEGIS_KB_DATABASE_URL=postgresql+asyncpg://aegis_kb:<password>@localhost:5432/aegis
AEGIS_KB_MIGRATION_DATABASE_URL=postgresql+asyncpg://aegis:<owner password>@localhost:5432/aegis
AEGIS_KB_VECTOR_BACKEND=pgvector
AEGIS_KB_EMBED_BACKEND=ollama
AEGIS_KB_EMBED_MODEL=nomic-embed-text            # ollama pull nomic-embed-text
AEGIS_KB_OBJECT_LOCAL_ROOT=/var/lib/aegis-kb/objects
```

**C. The default stack: Qdrant + Hugging Face TEI (bge-m3), the one Docker Compose starts.**

```bash
AEGIS_KB_VECTOR_BACKEND=qdrant
AEGIS_KB_QDRANT_URL=http://localhost:6333
AEGIS_KB_EMBED_BACKEND=tei
AEGIS_KB_EMBED_URL=http://localhost:8081
AEGIS_KB_EMBED_MODEL=BAAI/bge-m3
```

Each provider's variables, with a recipe per combination, are in
**[choosing providers](../../docs/guides/choosing-providers.md)**; every one of the 80-odd settings (chunking, retrieval, workers,
authentication) is in the **[configuration reference](../../docs/guides/configuration-reference.md)**.

### Things to know before you configure

* **`EMBED_DIM`**: leave it unset for every provider except `tei`. The service asks the model once at start-up. A value that
  disagrees with the model stops start-up with both numbers.
* **Changing the embedding model changes every vector.** Bump `AEGIS_KB_EMBED_VERSION` and run `aegis-kb reindex`
  ([operate it](#switch-the-embedding-model-or-the-vector-database)).
* **PostgreSQL roles.** `AEGIS_KB_DATABASE_URL` is a role that is *not* a superuser and does *not* own the tables, so row-level
  security always applies to it. `AEGIS_KB_MIGRATION_DATABASE_URL` is the owner, used only by `aegis-kb migrate`. The Docker stack
  creates both; elsewhere see [`docker/kb/postgres/init/01-roles.sh`](../../docker/kb/postgres/init/01-roles.sh).
* **Secrets** come from the environment or your secret manager; none has a default outside `local`.

---

## 4. Run it, each way, step by step

### Way 2: Docker Compose, the whole stack

```bash
cp docker/kb/.env.example docker/kb/.env     # set the three secrets; choose the parts (the file explains how)
make kb-up                                   # PostgreSQL, Qdrant, TEI (bge-m3), migrations, api, worker
make kb-load-pack PRODUCT=$(uuidgen)         # optional: index the sample pack and evaluate it
```

The first start downloads the embedding model (about 2.3 GB) and needs about 6 GB of RAM for it. The API is on
<http://localhost:8010> (`AEGIS_KB_PORT`). **`.env` decides which containers run**: `COMPOSE_PROFILES=qdrant,tei` starts Qdrant and
the TEI model server; leave them out when you use pgvector or a hosted API. Recipes are in `docker/kb/.env.example`.
Details and troubleshooting: [the Docker runbook](../../docs/runbooks/local-stack.md).

### Way 3: one container, against services you already have

The image runs three commands: `serve` (API), `worker` (sync worker) and `migrate`. Point it at your own PostgreSQL, model and
vector store, with no Compose file:

```bash
docker build -t aegis-kb services/kb        # or pull your registry's copy

docker run --rm --env-file kb.env aegis-kb migrate        # needs AEGIS_KB_MIGRATION_DATABASE_URL (the owner role)
docker run -d --name kb-api    --env-file kb.env -v kb-objects:/data/objects -p 8000:8000 aegis-kb serve
docker run -d --name kb-worker --env-file kb.env -v kb-objects:/data/objects --no-healthcheck aegis-kb worker
docker exec kb-api aegis-kb doctor
```

where `kb.env` is a plain `KEY=value` file with the variables from [configure it](#3-configure-it). Inside a container
`localhost` is the container itself: use the real host names of your database, model server and vector store
(`host.docker.internal` on Docker Desktop; on Linux add `--add-host host.docker.internal:host-gateway`). The image can only write
under `/data` (and `/tmp`), and a container's files vanish with it, so give the API and the worker the same volume or, better, use
S3: add `-v kb-objects:/data/objects` to both `docker run` lines (and leave `AEGIS_KB_OBJECT_LOCAL_ROOT` alone: it is already
`/data/objects`), and `--no-healthcheck` to the worker (the image's health check probes the API port). To include the in-process
`local` embedder, build with
`--build-arg UV_EXTRAS="--extra local"` (it brings PyTorch: a multi-gigabyte image).

### Way 4: from source with uv (no Docker for the service)

```bash
cd services/kb
uv sync --python 3.12
# put your variables in a .env here, or export them, then:
uv run aegis-kb migrate        # once, and after upgrades
uv run aegis-kb doctor
uv run aegis-kb serve --host 0.0.0.0 --port 8000
uv run aegis-kb worker         # in a second terminal or a supervisor
```

### Way 5: installed package (a wheel, or pip)

No uv, no checkout, nothing to compile. Build the wheel once, copy it anywhere (including hosts with no internet, if their
dependencies are mirrored) and install it:

```bash
cd services/kb && uv build --wheel            # -> dist/aegis_kb-<version>-py3-none-any.whl
python3.12 -m venv /opt/aegis-kb/venv
/opt/aegis-kb/venv/bin/pip install aegis_kb-<version>-py3-none-any.whl
/opt/aegis-kb/venv/bin/aegis-kb migrate        # the migrations ship inside the wheel
/opt/aegis-kb/venv/bin/aegis-kb serve --host 127.0.0.1 --port 8000
```

For the in-process `local` model add the extra: `pip install 'aegis_kb-<version>-py3-none-any.whl[local]'`.

### Way 6: as a Python library, inside your application

```python
from aegis_kb.config import get_settings
from aegis_kb.services import build_services

svc = await build_services(get_settings())            # builds every part named in the environment
try:
    await svc.pipeline.ingest(source, raw_document)            # parse, redact, chunk, embed, index
    answer = await svc.retriever.search(caller, request)       # hybrid search under the caller's permissions
finally:
    await svc.aclose()
```

A complete runnable version is [`examples/library_quickstart.py`](examples/library_quickstart.py). More, including running it
under your own variable names, in [using it in another application](../../docs/guides/using-as-a-library.md).

### Way 7: systemd on a Linux VM or bare metal

Ready-made units are in [`examples/deploy/systemd/`](examples/deploy/systemd/) (API and worker, an `EnvironmentFile`, hardening
options). The install steps are in the header of `aegis-kb-api.service`. They have not been run under systemd by the authors;
the service they start has been verified (ways 4 and 5).

### Way 8: Kubernetes

[`examples/deploy/kubernetes/aegis-kb.yaml`](examples/deploy/kubernetes/aegis-kb.yaml) holds a ConfigMap (the choice of parts), a
migration Job, API and worker Deployments with probes, a security context and a Service. Credentials live in a Secret you create.
The ConfigMap's defaults assume an S3 bucket reachable through the pod's identity (an IRSA role or a credentials Secret with `s3:ListBucket`, `GetObject`, `PutObject`, `DeleteObject`) and a PostgreSQL where a DBA has created the pgvector extension and schema; change them to what you have. Run the migration Job to completion before rolling out a new image (`kubectl apply` starts both at once), and delete the old Job first, since a Job's template cannot be changed. It parses as valid YAML but has **not been validated against a Kubernetes API server or applied to a cluster**: validate it
(`kubectl apply --dry-run=server`, kubeconform) and review it against your cluster's policies first. Use S3 for raw documents on
Kubernetes (a pod volume is not shared between replicas).

### Way 9: a Windows service

The service itself runs natively on Windows (ways 4 and 5 were verified on Windows). To run it as a service, wrap the command with a
service manager such as [NSSM](https://nssm.cc): program `...\venv\Scripts\aegis-kb.exe`, arguments `serve --host 127.0.0.1 --port 8000`,
and the variables as the service's environment; add a second service with the argument `worker`. The wrapper itself is not
verified here.

---

## 5. Use it

### Authentication

Every call carries a JWT signed with `AEGIS_KB_JWT_SECRET` (HS256) or an RS256/ES256 key pair. **Your application is the issuer**:
it states who the caller is and what they may see, and the service trusts nothing else (a product or group in a request body is
never believed).

| Claim | Meaning |
|---|---|
| `sub`, `iss`, `aud`, `exp` | caller id, issuer (`aegis-api` by default), audience (`aegis-kb`), expiry; all required |
| `product_ids` | the products (tenants) the caller may read or write |
| `groups` | the ACL groups the caller belongs to; a passage is visible only if one matches |
| `max_sensitivity` | the highest sensitivity level (1 to 3) the caller may see |
| `scopes` | `kb.read` (search), `kb.write` (ingest), `kb.admin` (everything) |

```python
import time, jwt
token = jwt.encode(
    {"sub": "alice", "iss": "aegis-api", "aud": "aegis-kb", "exp": int(time.time()) + 600,
     "product_ids": [PRODUCT], "groups": ["ops"], "max_sensitivity": 2, "scopes": "kb.admin"},
    SECRET, algorithm="HS256")
```

For local development only (`AEGIS_KB_ENV=local`), `AEGIS_KB_AUTH_DISABLED=true` skips tokens.

### REST API

Interactive docs at `/docs`; the machine-readable contract is [`schemas/openapi/kb.json`](../../schemas/openapi/kb.json).
Uploading a document, pushing records and starting a sync need an `Idempotency-Key` header (any unique string: a retry with the
same key returns the first result). Changing or deleting a source needs `If-Match` with the version you read.

```bash
PRODUCT=<the product UUID your token names>      # any UUID you choose, the same one in the token's product_ids
TOKEN=<a JWT: see the example above>
BASE=http://localhost:8000/api/v1/products/$PRODUCT
AUTH="Authorization: Bearer $TOKEN"
SOURCE_ID=<the id returned when you create a source>

# upload a document (parsed, redacted, chunked, embedded and indexed before the call returns)
curl -X POST "$BASE/knowledge/documents" -H "$AUTH" -H "Idempotency-Key: $(uuidgen)" \
     -F file=@runbook.md -F acl_groups=ops -F doc_type=runbook -F sensitivity=1

# search
curl -X POST "$BASE/knowledge/search" -H "$AUTH" -H "Content-Type: application/json" \
     -d '{"query": "the staging disk is almost full", "top_k": 5}'

# a source that is pulled (a directory the service may read, see AEGIS_KB_FS_ALLOWED_ROOTS)
curl -X POST "$BASE/knowledge-sources" -H "$AUTH" -H "Idempotency-Key: $(uuidgen)" -H "Content-Type: application/json" \
     -d '{"name":"runbooks","kind":"filesystem","config":{"root":"/data/knowledge"},"default_acl_groups":["ops"]}'
curl -X POST "$BASE/knowledge-sources/$SOURCE_ID:sync" -H "$AUTH" -H "Idempotency-Key: $(uuidgen)"
```

| Endpoint | Purpose |
|---|---|
| `POST …/knowledge/documents`, `POST …/knowledge/records` | push a file, or structured records (fixes, incidents, catalog items) |
| `GET/DELETE …/knowledge/documents[/{id}]` | list, inspect, remove; `POST …/documents/{id}:release` frees a quarantined one |
| `POST …/knowledge/search`, `…/similar-incidents` | hybrid search; similar past incidents |
| `…/knowledge-sources` (CRUD), `:sync`, `…/sync-runs` | pulled sources and their runs; dead letters can be retried |
| `GET …/knowledge/stats` | counts |
| `POST /hooks/kb/{product}/{source}` | an HMAC-signed webhook that triggers a sync (`AEGIS_KB_WEBHOOK_SECRET`) |
| `GET /healthz`, `/readyz`, `/metrics` | liveness; readiness of every dependency; Prometheus metrics |

A search answers with `passages` (each with a citation id, source, heading path, score) and `insufficient_evidence`. When fewer
than `AEGIS_KB_MIN_RELEVANT_PASSAGES` clear the relevance bar the list is empty and the flag is true: answer-generation code
should say it does not know instead of guessing. Pass `"include_low_relevance": true` to see weak matches (a search screen).

### Command line

| Command | Does |
|---|---|
| `aegis-kb serve` / `worker` / `migrate` | run the API, run the sync worker, apply database migrations |
| `aegis-kb providers` | list every selectable part and the variables that configure it |
| `aegis-kb doctor [--prepare]` | check each configured part; `--prepare` also creates missing collections, tables, buckets |
| `aegis-kb settings-check` | print the effective configuration, secrets masked |
| `aegis-kb load-pack <dir> --product-id <uuid> [--eval] [--force]` | load a pack of sources, files and records; `--force` re-indexes unchanged documents |
| `aegis-kb search "<question>" --product-id <uuid>` | one search from the terminal |
| `aegis-kb eval <golden.jsonl> --product-id <uuid>` | Recall@10, MRR@10 and refusal rate against your questions |
| `aegis-kb calibrate <golden.jsonl> --product-id <uuid>` | measure the relevance bar for your model |
| `aegis-kb reindex --model <id> --dim 0 --version <n>` | move to another embedding model without downtime |
| `aegis-kb copy-store --from <name>` | copy the index from another vector database into the configured one |
| `aegis-kb export-contracts [--check]` | regenerate or verify the OpenAPI and record schemas |

### Python library

See [way 6](#way-6-as-a-python-library-inside-your-application).

---

## 6. Operate it

**Health.** `GET /healthz` says the process is alive. `GET /readyz` checks PostgreSQL, the vector store, the object store and the
embedding model (a failing reranker only reports `degraded`: search continues without it). Point your orchestrator's readiness
probe at `/readyz`, never the liveness probe. With a hosted embedding provider the model check is a real (billed) embedding call;
the answer is reused for 30 seconds (5 after a failure), so probing every 10 seconds costs two calls a minute per replica. `GET /metrics` is Prometheus text; expose `/readyz` and `/metrics` on your internal
network only.

**Logs** are JSON lines on stdout; `AEGIS_KB_LOG_LEVEL` sets the level. Every request carries a trace id that is forwarded to the
model server.

**Migrations.** Run `aegis-kb migrate` (as the owner role) on first install and after each upgrade, before starting the new
version. They are additive; destructive changes ship one release later.

**Scaling.** API replicas are stateless: run as many as you need behind a load balancer. Workers can be run in any number; a source
is claimed by one worker at a time. Embedding calls from indexing are throttled below interactive queries
(`AEGIS_KB_EMBED_INGEST_CONCURRENCY`, `AEGIS_KB_EMBED_INTERACTIVE_CONCURRENCY`).

### Switch the embedding model or the vector database

Vectors from different models cannot be compared, and a new vector database starts empty while PostgreSQL still remembers every
document as indexed, so a normal sync would skip them. Both moves copy the existing index and never re-read a source or redact
again; text that was embedded before comes from the embedding cache, so a copy costs few or no model calls.

**New embedding model** (builds a new index beside the old one, checks it on your questions, then switches atomically):

```bash
aegis-kb reindex --model <new-model> --dim 0 --version 2 --golden questions.jsonl --product-id <uuid> --activate
# then, on every service: AEGIS_KB_EMBED_MODEL, AEGIS_KB_EMBED_VERSION and, if you set them, AEGIS_KB_EMBED_DIM,
# AEGIS_KB_EMBED_QUERY_TEMPLATE and AEGIS_KB_EMBED_URL, to the values you passed to reindex
```

Stop the sync workers and uploads while either move runs. Both verify the result chunk by chunk afterwards (text, access list,
sensitivity, version) and refuse to finish if the source changed meanwhile, so run it again once the writers are stopped. The
check holds a short fingerprint per chunk in memory (about 150 bytes each).

**New vector database** (for example Qdrant to pgvector):

1. Keep the old database running and reachable. Change `AEGIS_KB_VECTOR_BACKEND` (and its connection settings) to the new one.
2. `aegis-kb doctor --prepare` creates the empty index in the new database.
3. `aegis-kb copy-store --from qdrant` copies everything across into the empty target and verifies it (use `--allow-non-empty` to copy into one that already holds chunks). It cannot move between Elasticsearch and OpenSearch, because both read the single `AEGIS_KB_VECTOR_URL`: for that, `load-pack --force` or a full re-sync of your sources rebuilds the new index.
4. `aegis-kb eval questions.jsonl --product-id <uuid>` and compare with the numbers you had before; restart the services.

Re-run `aegis-kb calibrate` when you change the model, the reranker or the vector database: relevance scores differ between them.

### Back up and restore

Back up PostgreSQL (metadata, the embedding cache and, with pgvector, the vectors) and your vector database by its own means
(Qdrant snapshots, Elasticsearch/OpenSearch snapshots). The index is rebuildable from your sources (`load-pack --force`, or a
full sync), and re-embedding from text the embedding cache already holds costs few model calls. The raw-document store keeps
the original files as an archive; nothing reads them back yet, so it is not needed to restore the index.

### Security checklist

* Terminate TLS in front of the service; bind the service to a private address.
* A strong `AEGIS_KB_JWT_SECRET` (or an asymmetric key pair); rotate it like any signing key. Your application must be the only
  issuer of tokens.
* Use the least-privilege database roles described above; never give the service the owner role.
* Keep secrets in a secret manager or the orchestrator's secrets, not in images or committed `.env` files.
* `AEGIS_KB_PLUGINS` and dotted-path providers run code in the service process: treat them as operator configuration, reviewed like
  any dependency. The `local` providers can run model-repository code only if you enable `trust_remote_code`; leave it off.
* Redaction runs before storage, but it is a safety net, not a licence to ingest secrets: review what you point sources at.

---

## 7. What it works with

| Part | Providers | Checked against the real service |
|---|---|---|
| Vector database | `qdrant`, `pgvector`, `elasticsearch`, `opensearch` | yes: real Qdrant, pgvector, Elasticsearch 8.15 and OpenSearch 2.19 containers (not the managed cloud services) |
| Embedding model | `tei`, `openai` (OpenAI, Azure OpenAI, vLLM, LiteLLM, Voyage, Jina, Mistral, Together, Ollama's `/v1`), `ollama`, `cohere`, `gemini`, `bedrock`, `local` | `tei`: yes. `openai`: exercised once against TEI's OpenAI-compatible endpoint during development (not in the automated suite). The rest follow the vendor's published API and are tested against a stand-in |
| Reranker | `tei`, `cohere`, `jina`, `voyage`, `http` (any), `bedrock`, `local`, `none` | `tei`: yes. `http`: exercised once against TEI's `/rerank` during development (not in the automated suite). The rest: stand-in only |
| File storage | `local`, `s3` (AWS, MinIO, any S3-compatible) | `local` and MinIO: yes. AWS S3: not run. The service creates its bucket when missing: give its role `s3:ListBucket`, or create the bucket yourself |
| Metadata | PostgreSQL | yes (16) |

Every provider passes the same contract suite, so choosing one does not change what the pipeline can do. "Stand-in only" means the
provider's request and response handling is exercised against a scripted server that speaks the documented format; it has not
been called against the vendor's real service. Run `aegis-kb doctor` against yours before relying on one of those.
Not supported, and not claimed: databases other than PostgreSQL for metadata, and vector databases not in the list (Weaviate,
Milvus, Pinecone, Chroma, ...). Adding one is a [documented, tested extension point](../../docs/guides/adding-a-provider.md).

---

## 8. Develop and test

```bash
make kb-install     # Python 3.12 + uv
make kb-lint        # ruff + strict mypy
make kb-test        # unit + contract tests, no Docker needed (fake models, in-memory stores)
make kb-test-all    # + integration tests against real PostgreSQL, pgvector, Qdrant, Elasticsearch, OpenSearch, MinIO
make kb-contracts   # regenerate schemas/ after changing the API or a record model
```

Inside `services/kb` the same targets are `make <target>`. Quality gates, all enforced in CI: ruff, strict mypy, 85% line
coverage, contract drift check, the contract suites on every backend and every provider, dependency audit, image scan, and a test
that fails if a setting or a provider is not documented. The architecture decisions are in [`docs/adr`](../../docs/adr).

---

## 9. Troubleshooting

Start with `aegis-kb doctor`: it names the part that fails and why.

| Symptom | Cause and fix |
|---|---|
| `unknown vector store 'x': choose one of ...` | a typo in `AEGIS_KB_VECTOR_BACKEND`; the message lists the valid names |
| `... is for local/dev only` | `memory` and `fake` parts are refused when `AEGIS_KB_ENV` is `staging` or `prod` |
| `EMBED_DIM is 1024 but the openai embedder produces 1536-dimensional vectors` | remove `AEGIS_KB_EMBED_DIM`, or set it to what the model produces |
| `set AEGIS_KB_EMBED_API_KEY` / `set AEGIS_KB_EMBED_MODEL (for example ...)` | a required setting of the chosen provider is missing |
| `needs the Python package(s) ... pip install 'aegis-kb[local]'` | an optional provider whose dependency is not installed |
| `doctor` warns that related text does not score higher | wrong model name, or the model needs a query instruction (`AEGIS_KB_EMBED_QUERY_TEMPLATE`) |
| Search returns nothing after switching vector database | the new index is empty: run `aegis-kb copy-store --from <old>` (a normal sync skips unchanged documents) |
| `copy-store` or `reindex` fails with "does not match the source" | something was written while it ran: stop the sync workers and uploads and run it again |
| `insufficient_evidence: true` on a good question | too few passages clear the bar: run `aegis-kb calibrate`, or lower `AEGIS_KB_MIN_DENSE_SCORE` |
| Search finds fewer rows than expected with pgvector | keep `iterative_scan` on (the default); see the provider guide |
| 401 on every call | the token's `iss`, `aud`, expiry or signature do not match `AEGIS_KB_JWT_*` |
| 400 `Idempotency-Key header required` | uploading a document, pushing records and starting a sync need the header; any unique string |
| 403 `no access to this product` with `AUTH_DISABLED` | send `X-Dev-Product-Ids: <uuid>` (see the quick start) |
| `/readyz` is 503 | one dependency is down; the body says which |
| Containers start but the API never becomes healthy on first run | the model server is still downloading the embedding model (about 2.3 GB) |

---

## 10. Repository layout

```
services/kb/            this service (Python 3.12, FastAPI)
  src/aegis_kb/
    sources/            connectors: filesystem, git; record helpers
    parsing/            PDF, DOCX, HTML, Markdown, LaTeX, code, Jira, fix/incident/catalog/template records
    redaction/          pattern library, validators (Luhn, IBAN, Verhoeff, ...), quarantine rules
    chunking/           heading-aware, record, section, Jira, code (tree-sitter) chunkers
    providers/          the registry: how a name in the environment becomes an embedder, reranker, store ...
    embedding/          embedders and rerankers on a shared client (breaker, retries, priority), embedding cache, sparse encoder
    vectorstore/        the VectorStore interface and its implementations (Qdrant, pgvector, Elasticsearch, OpenSearch, memory)
    storage/            raw-document object store (local filesystem, S3-compatible)
    db/                 PostgreSQL metadata (RLS), repositories, Alembic migrations
    ingest/             pipeline, source sync, sync worker, model reindex, vector-store copy
    retrieval/          rewrite, fusion, hybrid retriever, similar-incident matcher
    evaluation/         metrics, golden sets, gates
    api/                REST API (auth, idempotency, problem+json, webhooks)
    doctor.py           `aegis-kb doctor`
    cli.py              `aegis-kb` commands
  examples/             library_quickstart.py; deploy/ (systemd units, a Kubernetes manifest)
  tests/                unit, contract (one suite per interface and per provider), integration (real services)
  Dockerfile
docker/kb/              docker-compose, PostgreSQL role bootstrap, .env.example
docs/guides/            choosing providers, configuration reference, using it in another application, adding a provider
schemas/                generated contracts: OpenAPI + record JSON Schemas (CI fails on drift)
packs/ritesync/         SAMPLE pack: knowledge, vocabulary and golden questions (example data; connects to nothing)
scripts/                pack generator, live smoke test
```

## 11. Status

| Area | State |
|---|---|
| Ingestion, redaction, chunking, embedding, indexing, retrieval, evaluation | Implemented and tested |
| Pluggable models, vector databases and storage | Implemented: [ADR 0006](../../docs/adr/0006-pluggable-providers.md) |
| Scheduling | A PostgreSQL-backed sync worker; Temporal replaces it with no pipeline change ([ADR 0005](../../docs/adr/0005-sync-worker-before-temporal.md)) |
| Connectors | Filesystem, git, push API. Confluence, SharePoint and Jira pull connectors are not in this release |
| Not in scope here | Connecting to any product's systems, answer generation (the AI agent), the audit ledger service, Kafka topics (`kb.ingest`) |
