# Choosing the parts: models, vector stores and storage from `.env`

Everything the pipeline talks to is chosen by name in the environment. The code does not change when you move from a
laptop to production, from Qdrant to PostgreSQL, or from a local model to a hosted one.

| Part | Variable | Names |
|---|---|---|
| Embedding model | `AEGIS_KB_EMBED_BACKEND` | `tei` `openai` `ollama` `cohere` `gemini` `bedrock` `local` (`fake` for tests) |
| Reranker | `AEGIS_KB_RERANK_BACKEND` | `tei` `cohere` `jina` `voyage` `http` `bedrock` `local` `none` (`fake` for tests) |
| Vector store | `AEGIS_KB_VECTOR_BACKEND` | `qdrant` `pgvector` `elasticsearch` `opensearch` (`memory` for tests) |
| Raw-document storage | `AEGIS_KB_OBJECT_BACKEND` | `local` `s3` (`memory` for tests) |
| Metadata | `AEGIS_KB_METADATA_BACKEND` | `pg` (`memory` for tests) |

Your own part is a name too (a dotted path or a plugin): see [adding-a-provider.md](adding-a-provider.md).

```bash
aegis-kb providers            # every name, which one is selected, and the variables that configure it
aegis-kb doctor               # check each configured part on its own (read-only)
aegis-kb doctor --prepare     # also create the collection, tables and bucket
```

`doctor` is the first thing to run after changing a setting. It builds each part separately, so one wrong value does not
hide the others, and it checks what goes wrong quietly when a model is swapped: the vector size matches `EMBED_DIM`, related
sentences score higher than unrelated ones (a wrong model name or a missing query instruction shows up here), and the
reranker puts the relevant text first.

## Recipes

Copy one into `docker/kb/.env` (or your own environment) and set the secrets.

### A. Everything local (the default): Qdrant + TEI

```bash
COMPOSE_PROFILES=qdrant,tei
AEGIS_KB_VECTOR_BACKEND=qdrant
AEGIS_KB_EMBED_BACKEND=tei
AEGIS_KB_EMBED_MODEL=BAAI/bge-m3
```

### B. One database for everything: PostgreSQL with pgvector

No Qdrant container. Metadata and vectors live in the same PostgreSQL.

```bash
COMPOSE_PROFILES=tei
AEGIS_KB_VECTOR_BACKEND=pgvector
```

See [pgvector](#pgvector) below.

### B2. Elasticsearch or OpenSearch

```bash
COMPOSE_PROFILES=tei,elasticsearch              # or: tei,opensearch
AEGIS_KB_VECTOR_BACKEND=elasticsearch           # or: opensearch
AEGIS_KB_VECTOR_URL=http://elasticsearch:9200   # or: http://opensearch:9200
```

The bundled container runs with security off: it is for trying the store locally. For a real cluster or a managed service, drop
the profile, set the URL and credentials, and see [elasticsearch and opensearch](#elasticsearch-and-opensearch) below.

### C. Hosted embeddings (OpenAI or any OpenAI-compatible server)

No model container. `EMBED_DIM` can stay unset: the pipeline asks the model once. Name the URL: the Docker stack otherwise
points at its own `tei` container.

```bash
COMPOSE_PROFILES=qdrant
AEGIS_KB_EMBED_BACKEND=openai
AEGIS_KB_EMBED_URL=https://api.openai.com/v1
AEGIS_KB_EMBED_API_KEY=sk-...
AEGIS_KB_EMBED_MODEL=text-embedding-3-small
```

### D. A model you already run (Ollama, vLLM, LiteLLM, Infinity, TEI elsewhere)

On Linux, `host.docker.internal` does not resolve inside a container unless you add `extra_hosts: ["host.docker.internal:host-gateway"]` (the Docker stack here does), and Ollama listens on loopback only unless it is started with `OLLAMA_HOST=0.0.0.0`.

```bash
COMPOSE_PROFILES=qdrant
AEGIS_KB_EMBED_BACKEND=ollama                          # or openai for vLLM and the rest
AEGIS_KB_EMBED_URL=http://host.docker.internal:11434
AEGIS_KB_EMBED_MODEL=nomic-embed-text
```

### E. Cohere for both embeddings and reranking

```bash
COMPOSE_PROFILES=qdrant
AEGIS_KB_EMBED_BACKEND=cohere
AEGIS_KB_EMBED_URL=https://api.cohere.com
AEGIS_KB_EMBED_API_KEY=...
AEGIS_KB_EMBED_MODEL=embed-v4.0
AEGIS_KB_RERANK_ENABLED=true
AEGIS_KB_RERANK_BACKEND=cohere
AEGIS_KB_RERANK_URL=https://api.cohere.com
AEGIS_KB_RERANK_API_KEY=...
AEGIS_KB_RERANK_MODEL=rerank-v3.5
```

### F. Existing infrastructure: your Qdrant, your S3

```bash
COMPOSE_PROFILES=tei
AEGIS_KB_QDRANT_URL=https://qdrant.internal:6333
AEGIS_KB_QDRANT_API_KEY=...
AEGIS_KB_OBJECT_BACKEND=s3
AEGIS_KB_S3_ENDPOINT_URL=https://s3.internal
AEGIS_KB_S3_BUCKET=knowledge-raw
AEGIS_KB_S3_ACCESS_KEY=...
AEGIS_KB_S3_SECRET_KEY=...
```

To add the TEI reranker to the Docker stack, add `rerank` to `COMPOSE_PROFILES` (not `--profile rerank`, which makes Compose ignore `COMPOSE_PROFILES`), set `AEGIS_KB_RERANK_ENABLED=true`, and recreate `api` and `worker`.

`COMPOSE_PROFILES` only matters for the Docker stack: it starts the containers for the parts you chose (`qdrant`, `tei`,
`elasticsearch`, `opensearch`, and `rerank` for a TEI reranker). Running the service outside Docker, leave it out.

## Embedding models

Variables shared by every embedder:

| Variable | Meaning |
|---|---|
| `AEGIS_KB_EMBED_MODEL` | model id as the provider knows it |
| `AEGIS_KB_EMBED_VERSION` | a number you raise when you change the model or how texts are prepared (it keys the cache and names the index generation) |
| `AEGIS_KB_EMBED_DIM` | vector size. **Leave it unset for every provider except `tei`**: the pipeline asks the model once at start-up and uses its answer. If you set it and it disagrees with the model, start-up stops with both numbers |
| `AEGIS_KB_EMBED_URL` | the server; each provider has a sensible default |
| `AEGIS_KB_EMBED_API_KEY` | for hosted providers; never logged and masked in `aegis-kb settings-check` |
| `AEGIS_KB_EMBED_BATCH_SIZE` | texts per request (a provider's own limit still applies: Cohere 96) |
| `AEGIS_KB_EMBED_QUERY_TEMPLATE` | instruction put around a *query*, for instruction-tuned models, for example `Instruct: retrieve relevant runbooks\nQuery: {query}` |
| `AEGIS_KB_EMBED_OPTIONS` | JSON merged into the provider's request body |
| `AEGIS_KB_EMBED_QUERY_OPTIONS` | JSON merged over `EMBED_OPTIONS` for queries only |

Keys in an `*_OPTIONS` JSON that start with `_` are instructions to the provider and are never sent to the server
(`_auth_header`, `_params`).

**Running in Docker Compose:** the compose file always passes `EMBED_URL` and `RERANK_URL` (defaulting to its own `tei`
and `rerank` containers) and `EMBED_MODEL` / `RERANK_MODEL` (defaulting to the BGE models). So with any provider other than
`tei`, set the URL and the model in `.env`. Outside Compose each provider falls back to its own default URL, and asks for
the model by name when you have not set one.

### `tei`: Hugging Face Text Embeddings Inference

```bash
AEGIS_KB_EMBED_BACKEND=tei
AEGIS_KB_EMBED_URL=http://embed:80
AEGIS_KB_EMBED_MODEL=BAAI/bge-m3
AEGIS_KB_EMBED_DIM=1024
# AEGIS_KB_EMBED_API_KEY=hf_...     # a bearer key: TEI behind a gateway, or a Hugging Face Inference Endpoint
```

### `openai`: any OpenAI-compatible `/embeddings` API

Covers OpenAI, Azure OpenAI, vLLM, LiteLLM, TEI's `/v1`, Ollama's `/v1`, Voyage, Jina, Mistral and Together.

```bash
AEGIS_KB_EMBED_BACKEND=openai
AEGIS_KB_EMBED_API_KEY=sk-...                  # required for api.openai.com, optional for a self-hosted server
AEGIS_KB_EMBED_MODEL=text-embedding-3-small
# AEGIS_KB_EMBED_URL=http://vllm:8000/v1       # default https://api.openai.com/v1; must include /v1
# AEGIS_KB_EMBED_OPTIONS={"dimensions": 512}   # shorter vectors from a model that supports it
```

Azure OpenAI:

```bash
AEGIS_KB_EMBED_URL=https://RESOURCE.openai.azure.com/openai/deployments/DEPLOYMENT
AEGIS_KB_EMBED_OPTIONS={"_auth_header":"api-key","_params":{"api-version":"2024-02-01"}}
```

Voyage and other providers that tell documents from queries take the mode as an option:
`AEGIS_KB_EMBED_OPTIONS={"input_type":"document"}` and `AEGIS_KB_EMBED_QUERY_OPTIONS={"input_type":"query"}`.

### `ollama`

```bash
AEGIS_KB_EMBED_BACKEND=ollama
AEGIS_KB_EMBED_MODEL=nomic-embed-text          # pull it first: ollama pull nomic-embed-text
# AEGIS_KB_EMBED_URL=http://gpu-box:11434      # default http://localhost:11434
# AEGIS_KB_EMBED_OPTIONS={"keep_alive":"30m"}
```

Some models want a prefix on queries (`search_query: {query}`) and on documents. The query side is
`EMBED_QUERY_TEMPLATE`; documents are embedded as extracted.

### `cohere`

```bash
AEGIS_KB_EMBED_BACKEND=cohere
AEGIS_KB_EMBED_API_KEY=...
AEGIS_KB_EMBED_MODEL=embed-v4.0
# AEGIS_KB_EMBED_OPTIONS={"output_dimension": 512}
```

Documents use Cohere's `search_document` input type and queries `search_query`.

### `gemini`: Google Gemini API

The Gemini embedding API with an API key from Google AI Studio. Documents and queries use Gemini's separate task types
(`RETRIEVAL_DOCUMENT` / `RETRIEVAL_QUERY`).

```bash
AEGIS_KB_EMBED_BACKEND=gemini
AEGIS_KB_EMBED_API_KEY=<Google AI Studio API key>
AEGIS_KB_EMBED_MODEL=gemini-embedding-001
AEGIS_KB_EMBED_DIM=768                         # sent as outputDimensionality (768, 1536 or 3072); unset = the model default (3072)
AEGIS_KB_EMBED_URL=https://generativelanguage.googleapis.com/v1beta   # name it under Docker Compose, which otherwise points at its own TEI container
# AEGIS_KB_EMBED_OPTIONS={"_max_batch": 100, "title": "Runbook"}
```

Under Docker Compose the same applies to the hosted rerankers (`cohere`, `jina`, `voyage`): set `AEGIS_KB_RERANK_URL` to the vendor's URL, or Compose passes its own TEI reranker's address.

`gemini-embedding-2` takes the task as a prefix on the text instead of a `taskType`; the client does that automatically for model
names that start with `gemini-embedding-2`. Google documents no maximum batch size; `_max_batch` (default 100) is a cap chosen
here. **Vertex AI** (OAuth service accounts) is not supported by this provider: Google documents only chat on Vertex's
OpenAI-compatible endpoint, so put a gateway such as LiteLLM in front of Vertex and use the `openai` provider. Gemini's own
OpenAI-compatible endpoint (`https://generativelanguage.googleapis.com/v1beta/openai/`) also works with the `openai` provider.

### `bedrock`: Amazon Bedrock

Amazon Titan Text Embeddings and Cohere Embed on Bedrock. There is no key to configure: credentials and region come from the
standard AWS chain (environment variables, a shared profile, an ECS/EKS role, an EC2 instance role), so nothing secret is
in `.env`.

```bash
AEGIS_KB_EMBED_BACKEND=bedrock
AEGIS_KB_EMBED_MODEL=amazon.titan-embed-text-v2:0   # or cohere.embed-english-v3, cohere.embed-multilingual-v3, cohere.embed-v4:0
# AEGIS_KB_EMBED_DIM=1024                           # Titan v2: 256|512|1024; Cohere v4: 256|512|1024|1536; unset = detected
AWS_DEFAULT_REGION=us-east-1                        # or "_region" below; else AWS_REGION
# AEGIS_KB_EMBED_OPTIONS={"_region":"us-east-1","_profile":"kb","_max_attempts":3,"_concurrency":8}
# AEGIS_KB_EMBED_OPTIONS={"_endpoint_url":"https://vpce-xxxx.bedrock-runtime.us-east-1.vpce.amazonaws.com"}   # a VPC endpoint
```

The IAM identity needs `bedrock:InvokeModel` on the model (and on the inference profile, if one is used) and access to the model
enabled in the Bedrock console. Titan accepts one text per call, so the client sends them concurrently (`_concurrency`);
Cohere is batched, at most 96 texts. Each call's own boto3 retries are counted once by the circuit breaker.

### `local`: a sentence-transformers model inside the process

No server. Needs the optional dependency (it brings PyTorch): `pip install 'aegis-kb[local]'`.

```bash
AEGIS_KB_EMBED_BACKEND=local
AEGIS_KB_EMBED_MODEL=BAAI/bge-m3               # a Hugging Face id or a local directory
# AEGIS_KB_EMBED_OPTIONS={"device":"cuda"}     # cpu, cuda, cuda:1, mps
# AEGIS_KB_EMBED_OPTIONS={"prompt_name":"query"}   # a prompt built into the model, applied to queries only
```

`trust_remote_code` is off. Turning it on runs code downloaded from the model repository: only for a reviewed model.

## Rerankers

A reranker re-scores the top candidates with a cross-encoder. It is off by default (`AEGIS_KB_RERANK_ENABLED=false`):
on CPU it costs about two seconds per passage, and retrieval then judges relevance by the dense similarity bar
(`AEGIS_KB_MIN_DENSE_SCORE`, measured with `aegis-kb calibrate`). Turn it on where you have a GPU or a hosted API.

| Variable | Meaning |
|---|---|
| `AEGIS_KB_RERANK_ENABLED` | `true` to use one |
| `AEGIS_KB_RERANK_BACKEND` | the name |
| `AEGIS_KB_RERANK_URL`, `_API_KEY`, `_MODEL` | as for embedders |
| `AEGIS_KB_RERANK_BATCH_SIZE` | texts per request |
| `AEGIS_KB_RERANK_TIMEOUT_S` | give up after this long: search then continues without it |
| `AEGIS_KB_RERANK_OPTIONS` | JSON merged into the request body; `_` keys steer the provider |

A reranker is never retried: a timeout means it is overloaded, and a retry only makes the user wait longer. Search
degrades to the dense score and says so in its response.

```bash
# tei (the default name)
AEGIS_KB_RERANK_BACKEND=tei
AEGIS_KB_RERANK_URL=http://rerank:80
AEGIS_KB_RERANK_MODEL=BAAI/bge-reranker-v2-m3

# cohere
AEGIS_KB_RERANK_BACKEND=cohere
AEGIS_KB_RERANK_API_KEY=...
AEGIS_KB_RERANK_MODEL=rerank-v3.5

# jina: hosted, or self-hosted through Infinity or vLLM
AEGIS_KB_RERANK_BACKEND=jina
AEGIS_KB_RERANK_API_KEY=...                    # needed only for the hosted URL
AEGIS_KB_RERANK_MODEL=jina-reranker-v2-base-multilingual
# AEGIS_KB_RERANK_URL=http://infinity.internal:7997
# AEGIS_KB_RERANK_OPTIONS={"_path": "/rerank"}

# voyage
AEGIS_KB_RERANK_BACKEND=voyage
AEGIS_KB_RERANK_API_KEY=...
AEGIS_KB_RERANK_MODEL=rerank-2

# bedrock: the Amazon Bedrock Rerank API (credentials and region from the standard AWS chain)
AEGIS_KB_RERANK_BACKEND=bedrock
AEGIS_KB_RERANK_MODEL=cohere.rerank-v3-5:0     # or amazon.rerank-v1:0 (not available in every region), or a full model ARN
AEGIS_KB_RERANK_OPTIONS={"_region":"us-west-2","_max_attempts":1}   # IAM: bedrock:Rerank and bedrock:InvokeModel; 10 requests/s per region

# local: a CrossEncoder in the process (pip install 'aegis-kb[local]')
AEGIS_KB_RERANK_BACKEND=local
AEGIS_KB_RERANK_MODEL=BAAI/bge-reranker-v2-m3
AEGIS_KB_RERANK_OPTIONS={"device":"cpu","max_length":512}

# none: no reranker at all
AEGIS_KB_RERANK_BACKEND=none
```

### `http`: any rerank endpoint

When the service you use is not one of the above, describe its request and response shape in `RERANK_OPTIONS`:

```bash
AEGIS_KB_RERANK_BACKEND=http
AEGIS_KB_RERANK_URL=http://rerank.internal:8082
AEGIS_KB_RERANK_OPTIONS={"_path":"/rerank","_query_field":"query","_documents_field":"texts","_results_field":"","_index_field":"index","_score_field":"score","_normalize":"none","_auth_header":"X-Api-Key"}
```

That example is TEI's own shape: `_results_field` empty means the response body is the list. `_normalize` turns raw
scores into 0..1: `none`, `sigmoid` (for logits) or `minmax` (relative to the candidates of one call). Any key
without a leading underscore is added to the request body.

## Vector stores

| | `qdrant` | `pgvector` | `elasticsearch` | `opensearch` |
|---|---|---|---|---|
| Runs as | its own service | an extension of the PostgreSQL you already run | Elasticsearch 8.11+ (self-managed, Elastic Cloud) | OpenSearch 2.11+ (self-managed, Amazon OpenSearch Service) |
| Dense search | HNSW, cosine | HNSW on `halfvec`, cosine | HNSW (`dense_vector`), optional `int8_hnsw` | HNSW (k-NN plugin, Lucene engine), cosine |
| Keyword half | sparse vectors with IDF kept by Qdrant | `sparsevec`, no IDF | `rank_features`, no IDF | `rank_features`, no IDF |
| Filters (product, ACL, sensitivity) | inside the index traversal | same SQL statement, iterative scans | inside the kNN clause | inside the kNN query |
| Model change without downtime | collection per model, alias swap | table per model, pointer row | index per model, alias swap | index per model, alias swap |
| You already run it for | vectors | PostgreSQL | search and logs | search and logs (AWS) |

"No IDF" means every query term counts the same, where Qdrant weighs rare terms above common ones. The retriever fuses the
dense and keyword lists by rank, which absorbs most of the difference, but run your golden questions (`aegis-kb eval`) after a
move.

All four pass the same contract suite (`tests/contract/test_vectorstore_contract.py`), so the choice does not change what the
pipeline can do.

### `qdrant`

```bash
AEGIS_KB_VECTOR_BACKEND=qdrant
AEGIS_KB_QDRANT_URL=http://qdrant:6333
AEGIS_KB_QDRANT_API_KEY=...                    # for a managed cluster
AEGIS_KB_QDRANT_COLLECTION=kb_chunks           # an alias; physical collections are versioned per model
```

### pgvector

Vectors live in the PostgreSQL you already run: dense vectors as `halfvec` with an HNSW index, keyword terms as `sparsevec`,
filters in the same SQL statement. One table per model (`kb_chunks__<model>_v<n>`) plus a one-row pointer table, so switching
to a new model is one transaction and readers see the old or the new index, never a mix.

```bash
AEGIS_KB_VECTOR_BACKEND=pgvector
AEGIS_KB_PGVECTOR_SCHEMA=kb_vectors        # lower-case letters, digits, _ ; the Docker stack creates this one
AEGIS_KB_PGVECTOR_TABLE=kb_chunks          # tables: kb_chunks__<model>_v<n> and kb_chunks__active
# AEGIS_KB_PGVECTOR_URL=                   # empty: reuse the metadata database (AEGIS_KB_DATABASE_URL); or name another one
# AEGIS_KB_HNSW_M=16                       # index build: connections per node
# AEGIS_KB_HNSW_EF_CONSTRUCT=128           # index build quality, applied when a table is created
# AEGIS_KB_HNSW_EF_SEARCH=100              # query time: recall against latency
# AEGIS_KB_VECTOR_OPTIONS={"iterative_scan":"relaxed_order","max_scan_tuples":20000}
```

**One-time setup by a DBA.** PostgreSQL with pgvector **0.8 or newer** (for example the `pgvector/pgvector:pg16` image;
the Docker stack here already uses it):

```sql
CREATE EXTENSION IF NOT EXISTS vector;                       -- as a superuser
CREATE SCHEMA IF NOT EXISTS kb_vectors AUTHORIZATION aegis_kb;   -- the schema the service role may create tables in
```

After that the service role needs no more than DML on the tables it creates. If it lacks a right on first start,
`aegis-kb doctor --prepare` prints the exact statement a DBA has to run.

**What to know before choosing it over Qdrant**

* **Filters on large, mixed tables.** HNSW is scanned first and filtered afterwards, so a narrow filter (one product among many,
  a small ACL group) can return fewer rows than asked for. pgvector 0.8's *iterative scan* keeps walking the index until enough
  rows pass; it is on by default (`relaxed_order`). On a benchmark of 20,000 vectors across 10 products, a filter that passes
  about 7% of rows returned all 10 requested rows with it, and 2.7 of 10 without it. Leave it on.
* **Recall is a setting.** `HNSW_EF_SEARCH` trades latency for recall (p50 about 15 ms at 100 on that benchmark). The benchmark
  used random vectors, which are the hardest case for HNSW, so real embeddings recall better than its absolute numbers; measure
  on your own data with `aegis-kb eval` before relying on it.
* **Keyword half is weaker.** Qdrant weighs rare terms above common ones using statistics it keeps; PostgreSQL cannot give an
  index those statistics, so in pgvector every query term counts the same. The retriever fuses the dense and keyword lists by
  rank, which absorbs most of the difference, but the golden set must be run again after a move (ADR 0001 says the same).
* **Limits.** Vectors up to 4,000 dimensions; a chunk with more than 1,000 distinct terms keeps its 1,000 heaviest.
* **Not implemented here:** row-level security on the vector tables, per-product partitions and a statement timeout, which the
  TRD describes for the production PostgreSQL platform. Product and ACL isolation is the mandatory search filter, proven by the
  same contract suite as every other store.

### `elasticsearch` and `opensearch`

One implementation, two engines, talking their REST APIs directly (no client library, so no product check that refuses the
other engine). Each model gets its own index, and the active one is exposed through an alias, so switching to a new model is one
atomic alias swap.

**Elasticsearch** (Elastic Cloud, an API key):

```bash
AEGIS_KB_VECTOR_BACKEND=elasticsearch
AEGIS_KB_VECTOR_URL=https://my-deployment.es.us-east-1.aws.found.io:443
AEGIS_KB_VECTOR_API_KEY=<the "encoded" key from Kibana > Stack Management > API keys>
AEGIS_KB_VECTOR_INDEX=kb_chunks
AEGIS_KB_VECTOR_OPTIONS={"timeout_s": 30, "refresh": "wait_for", "shards": 1, "replicas": 1}
# "index_type": "int8_hnsw" in the options: about 4x less memory, slightly lower recall
AEGIS_KB_HNSW_EF_SEARCH=200
```

Self-managed with basic authentication and a private CA:

```bash
AEGIS_KB_VECTOR_BACKEND=elasticsearch
AEGIS_KB_VECTOR_URL=https://es.internal.example.com:9200
AEGIS_KB_VECTOR_USERNAME=aegis_kb
AEGIS_KB_VECTOR_PASSWORD=<password>
AEGIS_KB_VECTOR_OPTIONS={"verify": "/etc/ssl/certs/internal-ca.pem", "timeout_s": 30, "shards": 3, "replicas": 1}
```

**OpenSearch** (self-managed, or Amazon OpenSearch Service with fine-grained access control):

```bash
AEGIS_KB_VECTOR_BACKEND=opensearch
AEGIS_KB_VECTOR_URL=https://search-aegis-abc123.us-east-1.es.amazonaws.com
AEGIS_KB_VECTOR_USERNAME=aegis_kb
AEGIS_KB_VECTOR_PASSWORD=<password>
AEGIS_KB_VECTOR_OPTIONS={"timeout_s": 30, "refresh": "wait_for", "shards": 2, "replicas": 1}
# AEGIS_KB_VECTOR_API_KEY=<token>      # sends "Authorization: Bearer <token>" instead of basic authentication
```

Settings they read: `VECTOR_URL` (required), `VECTOR_API_KEY` or `VECTOR_USERNAME` + `VECTOR_PASSWORD` (not both; a URL with
embedded credentials is refused), `VECTOR_INDEX` (the index and alias prefix), and in `VECTOR_OPTIONS`: `verify` (`true`, `false` or a
CA bundle path), `timeout_s`, `refresh` (`wait_for` default, `true` or `false`), `shards`, `replicas`, `index_type`
(Elasticsearch only). The API key needs, on `kb_chunks*`: `create_index`, `manage`, `read`, `write`, `delete`,
`view_index_metadata`.

**Know before you choose it**

* **Recall depends on `HNSW_EF_SEARCH`, most on a large single-segment index.** On a benchmark of 20,000 random 1024-dimensional
  vectors, a query filtered to one product of ten had recall@10 of 1.00 on both engines (a selective filter falls back to an
  exact scan). An unfiltered query over all products had recall 0.76 on Elasticsearch and 0.72 on OpenSearch at
  `HNSW_EF_SEARCH=100`, and 0.985 and 0.95 at 400, but after the index was force-merged into one segment it fell to 0.31 and
  0.29 at 100 and needed 800 to reach 0.9. Random vectors are the hardest case; measure on your own data with `aegis-kb eval`, and
  raise `HNSW_EF_SEARCH` (400 to 800) for a large merged index. On OpenSearch's Lucene engine there is no query-time `ef_search`,
  so the value becomes `k`.
* **Refresh.** The default `refresh: wait_for` makes a write visible to the next read, which `aegis-kb reindex` and `copy-store`
  rely on when they check counts after copying. `refresh: false` is faster for bulk loads, but then reads, those count checks
  and by-query deletes lag by up to the engine's refresh interval.
* **Size.** Vectors are kept in `_source` as well as in the index, because changing a document's access list re-indexes it
  without re-embedding. Plan for roughly twice the vector storage.
* **Keyword half has no IDF** (see the table), weights keep about three significant digits, and a query keeps its 1,000 heaviest terms.
* **Dropping a generation** is not atomic with the active-generation check: do not activate and drop the same generation at once.
* **Not supported:** AWS SigV4 (IAM-only domains: use fine-grained access control with a user), OpenSearch Serverless and Elastic
  Serverless. Only Elasticsearch 8.15 and OpenSearch 2.19 were run; the 8.11 and 2.11 minimums are conservative.

## What has been checked against the real service

Every provider passes the shared contract suites against a scripted fake server that speaks its documented request and
response format. That proves its parsing, ordering, retries and error handling. It does not prove the vendor's server
behaves as documented. This is what has also been run against the real thing:

| Provider | Checked against the real service |
|---|---|
| `tei` embedder and reranker | yes: the Hugging Face TEI container, bge-m3 and bge-reranker-v2-m3 |
| `openai` embedder | once, during development, against TEI's OpenAI-compatible `/v1/embeddings` (learned the 1024 dimensions, deterministic vectors); not in the automated suite. Not against api.openai.com or Azure |
| `http` reranker | once, during development, against TEI's `/rerank`; not in the automated suite |
| `qdrant`, `pgvector`, `pg`, `s3` on MinIO | yes: the integration suite starts the real service. AWS S3 itself is not run |
| `elasticsearch`, `opensearch` | yes: Elasticsearch 8.15.0 and OpenSearch 2.19.6 containers, including basic authentication and API keys against a secured Elasticsearch. Not against Elastic Cloud or Amazon OpenSearch Service |
| `ollama`, `cohere`, `gemini`, `bedrock` embedders | not yet: request and response shapes follow the vendor documentation (the Gemini and Bedrock modules cite the vendor pages read on 2026-10-14; the others follow the vendors' published APIs). Bedrock is also checked against a local server that verifies the signed request |
| `cohere`, `jina`, `voyage`, `bedrock` rerankers | not yet: same |
| `local` embedder and reranker | not yet: tested with a stand-in for `sentence-transformers` (it brings PyTorch) |

Run `aegis-kb doctor` against your own service before relying on one of the unchecked ones; it takes a few seconds and
catches a wrong model name, a wrong size and an unreachable endpoint.

## Changing the model later

Embeddings from different models cannot be compared, so a model change builds a new index beside the old one,
checks it on your golden questions, and only then switches reads:

```bash
aegis-kb reindex --model text-embedding-3-large --dim 0 --version 2 --golden questions.jsonl --product-id <uuid> --activate
```

It works with every embedder and every vector store. Then set `EMBED_MODEL` and `EMBED_VERSION` to the new values on every
service. Raw documents are not re-read and nothing is redacted again: chunks are copied from the store and re-embedded.

## When something is wrong

| Symptom at start-up | Cause |
|---|---|
| `unknown vector store 'x': choose one of ...` | a typo in `AEGIS_KB_VECTOR_BACKEND`; the message lists the valid names |
| `... is for local/dev only` | `memory` and `fake` parts are refused when `AEGIS_KB_ENV` is `staging` or `prod` |
| `needs the Python package(s) ... Install it with: pip install 'aegis-kb[local]'` | an optional provider whose dependency is missing |
| `EMBED_DIM is 1024 but the openai embedder (...) produces 1536-dimensional vectors` | remove `EMBED_DIM`, or set it to what the model produces |
| `set AEGIS_KB_EMBED_API_KEY` / `set AEGIS_KB_EMBED_MODEL (for example ...)` | a required setting of the chosen provider is missing |
| `aegis-kb doctor` shows `WARN ... related text does not score higher` | wrong model name, or the model needs a query instruction (`EMBED_QUERY_TEMPLATE`) |
