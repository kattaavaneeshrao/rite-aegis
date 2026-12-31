# Configuration reference

Every setting is an environment variable named `AEGIS_KB_` + the setting name in capitals (`embed_model` is
`AEGIS_KB_EMBED_MODEL`). They can be set in the real environment, in a `.env` file next to where the process starts, or in
the `environment:` of a container or unit. A variable that is set but **empty** counts as not set.

* Lists are comma-separated (`AEGIS_KB_PLUGINS=a.b,c.d`) or JSON (`AEGIS_KB_FS_ALLOWED_ROOTS=["/data/knowledge"]`).
* `*_options` settings are JSON objects: `AEGIS_KB_EMBED_OPTIONS={"dimensions": 512}`.
* Secrets (`*_API_KEY`, `*_PASSWORD`, `JWT_SECRET`, ...) are masked by `aegis-kb settings-check`, never logged, and never put in
  an error message.
* To run the service inside an application that has its own naming, set `KB_ENV_PREFIX` (for example `MYAPP_KB_`) in the real
  environment before the first import. Then every name below starts with that prefix instead, and error messages say so.

`aegis-kb settings-check` prints the effective values; `aegis-kb providers` lists the choices for the `*_BACKEND` settings;
`aegis-kb doctor` checks that they work. The choices and recipes are in [choosing-providers.md](choosing-providers.md).

## General

| Setting | Default | Meaning |
|---|---|---|
| `env` | `local` | `local`, `dev`, `staging` or `prod`. Outside `local` a real JWT secret is required (the placeholders from the example files are refused); in `staging` and `prod` the in-memory and fake parts are also refused |
| `log_level` | `INFO` | Python log level; logs are JSON on stdout |
| `plugins` | none | Modules imported at start-up so the providers they register are available ([adding-a-provider.md](adding-a-provider.md)) |

## Which parts run

| Setting | Default | Meaning |
|---|---|---|
| `metadata_backend` | `pg` | Metadata: `pg` (PostgreSQL), `memory` (tests and trials only) or a plugin |
| `vector_backend` | `qdrant` | Vector store: `qdrant`, `pgvector`, `elasticsearch`, `opensearch`, `memory` (tests) or a plugin |
| `embed_backend` | `tei` | Embedding model: `tei`, `openai`, `ollama`, `cohere`, `gemini`, `bedrock`, `local`, `fake` (tests) or a plugin |
| `rerank_backend` | `tei` | Reranker: `tei`, `cohere`, `jina`, `voyage`, `http`, `bedrock`, `local`, `fake` (tests), `none` or a plugin |
| `object_backend` | `local` | Raw documents: `local` (a directory), `s3` (S3, MinIO, any S3-compatible), `memory` (tests) or a plugin |

## Metadata database (PostgreSQL)

| Setting | Default | Meaning |
|---|---|---|
| `database_url` | `postgresql+asyncpg://aegis_kb:aegis_kb@localhost:5432/aegis` | What the service connects as: not a superuser, not the table owner, so row-level security always applies |
| `migration_database_url` | `postgresql+asyncpg://aegis:aegis@localhost:5432/aegis` | The owner role, used only by `aegis-kb migrate` |
| `db_pool_size` | `10` | Connections per process |
| `db_statement_timeout_ms` | `5000` | Server-side limit for one statement |
| `db_schema` | `ai` | Schema of the metadata tables, their version table and the queue functions (lower-case letters, digits, `_`). Set it in the process environment: the tables are defined from it at start-up. Lets several environments share one database (`aegis_dev_kb`, `aegis_sit_kb`); point `pgvector_schema` at the same schema to keep the vectors there too |

## Vector stores

| Setting | Default | Meaning |
|---|---|---|
| `vector_options` | `{}` | JSON for the chosen store (pgvector: `iterative_scan`, `max_scan_tuples`; Elasticsearch and OpenSearch: TLS `verify`, `timeout_s`, `refresh`, shards, replicas) |
| `vector_url` | none | The server, for `elasticsearch`, `opensearch` and plugin stores |
| `vector_api_key` | none | API key for those servers |
| `vector_username`, `vector_password` | none | HTTP basic authentication, when the server uses it instead of a key |
| `vector_index` | `kb_chunks` | Index-name prefix for `elasticsearch` and `opensearch` |
| `pgvector_url` | none | Another database for pgvector; empty means the metadata database |
| `pgvector_schema` | `public` | Schema the vector tables live in (lower-case letters, digits, `_`) |
| `pgvector_table` | `kb_chunks` | Table-name prefix; tables are `<prefix>__<model>_v<n>` |
| `qdrant_url` | `http://localhost:6333` | Qdrant server |
| `qdrant_api_key` | none | Qdrant API key (managed clusters) |
| `qdrant_collection` | `kb_chunks` | Collection alias; physical collections are versioned per model |
| `qdrant_timeout_s` | `30` | Generous on purpose: creating the collection applies many index operations in order |
| `hnsw_m` | `16` | Index build: connections per node (Qdrant, pgvector, Elasticsearch, OpenSearch) |
| `hnsw_ef_construct` | `128` | Index build quality |
| `hnsw_ef_search` | `100` | Query-time recall against latency |

## Embedding model

| Setting | Default | Meaning |
|---|---|---|
| `embed_url` | `http://localhost:8081` | The model server. Each provider has its own default when this is not set (outside Docker Compose) |
| `embed_api_key` | none | For hosted providers; also a bearer key for TEI behind a gateway |
| `embed_model` | `BAAI/bge-m3` | Model id as the provider names it. Required for `openai`, `ollama`, `cohere`, `gemini` and `bedrock` |
| `embed_version` | `1` | Raise it whenever the model or the way texts are prepared changes; it keys the embedding cache and names the index generation |
| `embed_dim` | `1024` for `tei`, otherwise asked of the model | Vector size. Leave it unset to detect it; a value that disagrees with the model stops start-up |
| `embed_options` | `{}` | JSON merged into the provider's request. Keys starting with `_` steer the provider and are not sent |
| `embed_query_options` | `{}` | Merged over `embed_options` for queries only |
| `embed_batch_size` | `64` | Texts per request (a provider's own limit still applies) |
| `embed_query_template` | `{query}` | Wraps a query, for instruction-tuned models: `Instruct: ...\nQuery: {query}`. A backslash and `n` is turned into a line break, so it works unquoted in a `.env` file |
| `embed_timeout_s` | `60` | Per request |
| `embed_ingest_concurrency` | `2` | Parallel requests for background indexing |
| `embed_interactive_concurrency` | `8` | Parallel requests for a user's query. Indexing waits while any query is in flight |

## Reranker

| Setting | Default | Meaning |
|---|---|---|
| `rerank_enabled` | `false` | Off by default: on CPU a cross-encoder costs about two seconds per passage |
| `rerank_url` | `http://localhost:8082` | The server |
| `rerank_api_key` | none | For hosted providers |
| `rerank_model` | `BAAI/bge-reranker-v2-m3` | Model id. Required for `cohere`, `jina`, `voyage` and `bedrock` |
| `rerank_options` | `{}` | JSON merged into the request; `_` keys describe the endpoint for the `http` provider |
| `rerank_timeout_s` | `15` | Beyond this, search continues without it |
| `rerank_batch_size` | `32` | Texts per request |

## Raw documents (object storage)

| Setting | Default | Meaning |
|---|---|---|
| `store_raw` | `true` | Keep the original file in the object store as an archive. Nothing reads it back yet: it is not needed to rebuild the index |
| `object_local_root` | `./.data/objects` | Directory for the `local` backend |
| `s3_endpoint_url` | none | For MinIO and other S3-compatible stores; empty for AWS |
| `s3_bucket` | `aegis-kb-raw` | Bucket name |
| `s3_access_key`, `s3_secret_key` | none | Credentials; empty uses the standard AWS credential chain |
| `s3_region` | `us-east-1` | Region |

## Chunking and redaction

| Setting | Default | Meaning |
|---|---|---|
| `chunk_min_tokens`, `chunk_max_tokens` | `400`, `800` | Target chunk size |
| `chunk_overlap_ratio` | `0.15` | Overlap between neighbouring chunks, below 0.5 |
| `quarantine_high_findings` | `5` | A document with this many high-severity secret or personal-data findings is quarantined, not indexed (private keys always are) |
| `max_document_bytes` | `26214400` | Largest accepted upload (25 MiB) |
| `max_request_bytes` | `8388608` | Largest accepted JSON body: records, search, sources (8 MiB). Larger requests, and any request without a valid token, are refused before the body is read |

## Retrieval

| Setting | Default | Meaning |
|---|---|---|
| `retrieve_vector_top_k`, `retrieve_keyword_top_k` | `50`, `50` | Candidates from each half of the hybrid search |
| `rrf_k` | `60` | Reciprocal-rank-fusion constant |
| `candidate_limit` | `60` | Candidates kept after fusion |
| `top_k_ask`, `top_k_fix` | `8`, `12` | Passages returned for a question and for a fix suggestion |
| `min_relevant_passages` | `2` | Fewer than this above the bar: the answer is "insufficient evidence" |
| `min_rerank_score` | `0.30` | The relevance bar when a reranker runs |
| `min_dense_score` | `0.45` | The relevance bar without one. Measure it with `aegis-kb calibrate` for your model |
| `max_chunks_per_document` | `3` | Diversity: at most this many passages from one document |
| `context_token_budget` | `16000` | Upper bound on the text returned |
| `similar_key_weight`, `similar_vector_weight` | `0.6`, `0.4` | Similar-incident ranking: exact keys against text similarity |
| `vocabulary_path` | none | A product vocabulary (YAML) used to rewrite queries |

## Ingestion workers

| Setting | Default | Meaning |
|---|---|---|
| `sync_concurrency` | `4` | Documents processed at once within a source |
| `max_attempts` | `5` | Retries before a document goes to the dead-letter list |
| `worker_poll_seconds` | `2` | How often an idle worker looks for work |
| `worker_heartbeat_seconds` | `10` | A running job proves it is alive this often, for the whole run (listing included). Must be below `worker_stale_after_seconds` |
| `worker_stale_after_seconds` | `60` | A job with no heartbeat for this long is returned to the queue |
| `fs_allowed_roots` | none | Directories a filesystem source may read. Empty means none are allowed |

## Authentication

| Setting | Default | Meaning |
|---|---|---|
| `auth_disabled` | `false` | Local development only (honoured only when `env` is `local`); there are no tokens, and callers name themselves with headers: `X-Dev-Product-Ids` (required, or every call is 403) and `X-Dev-Groups` |
| `jwt_algorithm` | `HS256` | `HS256`, `RS256` or `ES256` |
| `jwt_secret` | none | Shared secret for `HS256`. Required whenever `env` is not `local`; a placeholder from an example file is refused |
| `jwt_public_key` | none | Public key (PEM) for `RS256` and `ES256` |
| `jwt_audience`, `jwt_issuer` | `aegis-kb`, `aegis-api` | What a token must carry in `aud` and `iss` |
| `webhook_secret` | none | HMAC secret that signs inbound source webhooks; empty disables them |
