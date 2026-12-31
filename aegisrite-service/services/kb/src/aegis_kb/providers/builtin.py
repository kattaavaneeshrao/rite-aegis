"""The providers that ship with the service. Targets are strings, so nothing heavy is imported until one is used."""

from __future__ import annotations

from aegis_kb.providers.registry import register

_F = "aegis_kb.providers.factories"


def _reg(kind: str, name: str, target: str, **kw: object) -> None:
    register(kind, name, target, builtin=True, **kw)  # type: ignore[arg-type]


# --- embedders ---------------------------------------------------------------------------------------------
_reg(
    "embedder",
    "tei",
    f"{_F}:tei_embedder",
    summary="Hugging Face Text Embeddings Inference server (bge-m3, e5, Qwen3-Embedding, ...)",
    settings=("EMBED_URL", "EMBED_MODEL", "EMBED_DIM", "EMBED_BATCH_SIZE", "EMBED_QUERY_TEMPLATE"),
)
_reg(
    "embedder",
    "openai",
    "aegis_kb.embedding.openai:OpenAIEmbedder",
    summary="Any OpenAI-compatible /embeddings API: OpenAI, Azure OpenAI, vLLM, LiteLLM, Ollama /v1, Voyage, Jina, Mistral, Together",
    settings=("EMBED_URL", "EMBED_API_KEY", "EMBED_MODEL", "EMBED_DIM", "EMBED_OPTIONS"),
)
_reg(
    "embedder",
    "ollama",
    "aegis_kb.embedding.ollama:OllamaEmbedder",
    summary="Ollama's native /api/embed (nomic-embed-text, mxbai-embed-large, bge-m3, ...)",
    settings=("EMBED_URL", "EMBED_MODEL", "EMBED_DIM", "EMBED_OPTIONS"),
)
_reg(
    "embedder",
    "cohere",
    "aegis_kb.embedding.cohere:CohereEmbedder",
    summary="Cohere Embed v3/v4 (separate document and query input types)",
    settings=("EMBED_API_KEY", "EMBED_MODEL", "EMBED_DIM", "EMBED_URL", "EMBED_OPTIONS"),
)
_reg(
    "embedder",
    "gemini",
    "aegis_kb.embedding.gemini:GeminiEmbedder",
    summary="Google Gemini embedding API (gemini-embedding, text-embedding-004; document and query task types)",
    settings=("EMBED_API_KEY", "EMBED_MODEL", "EMBED_DIM", "EMBED_URL", "EMBED_OPTIONS"),
)
_reg(
    "embedder",
    "bedrock",
    "aegis_kb.embedding.bedrock:BedrockEmbedder",
    summary="Amazon Bedrock (Titan Text Embeddings, Cohere Embed on Bedrock); AWS credentials from the standard chain",
    settings=("EMBED_MODEL", "EMBED_DIM", "EMBED_OPTIONS"),
)
_reg(
    "embedder",
    "local",
    "aegis_kb.embedding.local:LocalEmbedder",
    summary="A sentence-transformers model run in this process (no server; CPU or GPU)",
    settings=("EMBED_MODEL", "EMBED_DIM", "EMBED_OPTIONS"),
    requires=("sentence_transformers",),
    extra="local",
)
_reg(
    "embedder",
    "fake",
    f"{_F}:fake_embedder",
    summary="Hashed bag of words: tests and offline development only",
    settings=("EMBED_DIM",),
    dev_only=True,
)

# --- rerankers ---------------------------------------------------------------------------------------------
_reg(
    "reranker",
    "tei",
    f"{_F}:tei_reranker",
    summary="Hugging Face TEI cross-encoder (bge-reranker-v2-m3, ...)",
    settings=("RERANK_URL", "RERANK_MODEL", "RERANK_BATCH_SIZE", "RERANK_TIMEOUT_S"),
)
_reg(
    "reranker",
    "cohere",
    "aegis_kb.embedding.rerank_http:cohere_reranker",
    summary="Cohere Rerank API",
    settings=("RERANK_API_KEY", "RERANK_MODEL", "RERANK_URL", "RERANK_OPTIONS"),
)
_reg(
    "reranker",
    "jina",
    "aegis_kb.embedding.rerank_http:jina_reranker",
    summary="Jina Rerank API, also served by Infinity and vLLM",
    settings=("RERANK_API_KEY", "RERANK_MODEL", "RERANK_URL", "RERANK_OPTIONS"),
)
_reg(
    "reranker",
    "voyage",
    "aegis_kb.embedding.rerank_http:voyage_reranker",
    summary="Voyage AI Rerank API",
    settings=("RERANK_API_KEY", "RERANK_MODEL", "RERANK_URL", "RERANK_OPTIONS"),
)
_reg(
    "reranker",
    "http",
    "aegis_kb.embedding.rerank_http:http_reranker",
    summary="Any rerank endpoint: RERANK_OPTIONS says the request and response shape",
    settings=("RERANK_URL", "RERANK_API_KEY", "RERANK_MODEL", "RERANK_OPTIONS"),
)
_reg(
    "reranker",
    "bedrock",
    "aegis_kb.embedding.rerank_bedrock:BedrockReranker",
    summary="Amazon Bedrock Rerank API (Cohere Rerank, Amazon Rerank); AWS credentials from the standard chain",
    settings=("RERANK_MODEL", "RERANK_OPTIONS"),
)
_reg(
    "reranker",
    "local",
    "aegis_kb.embedding.rerank_local:LocalReranker",
    summary="A sentence-transformers CrossEncoder run in this process",
    settings=("RERANK_MODEL", "RERANK_OPTIONS"),
    requires=("sentence_transformers",),
    extra="local",
)
_reg(
    "reranker",
    "fake",
    f"{_F}:fake_reranker",
    summary="Term overlap: tests and offline development only",
    dev_only=True,
)
_reg("reranker", "none", f"{_F}:no_reranker", summary="No reranker: relevance is the dense similarity bar")

# --- vector stores -----------------------------------------------------------------------------------------
_reg(
    "vector_store",
    "qdrant",
    f"{_F}:qdrant_vector_store",
    summary="Qdrant: dense + sparse vectors, payload filters, versioned collections behind an alias",
    settings=("QDRANT_URL", "QDRANT_API_KEY", "QDRANT_COLLECTION", "HNSW_M", "HNSW_EF_CONSTRUCT"),
)
_reg(
    "vector_store",
    "pgvector",
    "aegis_kb.vectorstore.pgvector:PgVectorStore",
    summary="PostgreSQL with the pgvector extension: dense halfvec + sparsevec, one database for everything",
    settings=("PGVECTOR_URL", "PGVECTOR_SCHEMA", "PGVECTOR_TABLE", "HNSW_M", "HNSW_EF_CONSTRUCT"),
)
_reg(
    "vector_store",
    "elasticsearch",
    "aegis_kb.vectorstore.search_engine:ElasticsearchStore",
    summary="Elasticsearch 8+ (Elastic Cloud, self-managed): dense_vector kNN plus a sparse keyword field, alias-switched indexes",
    settings=(
        "VECTOR_URL",
        "VECTOR_API_KEY",
        "VECTOR_USERNAME",
        "VECTOR_PASSWORD",
        "VECTOR_INDEX",
        "VECTOR_OPTIONS",
    ),
)
_reg(
    "vector_store",
    "opensearch",
    "aegis_kb.vectorstore.search_engine:OpenSearchStore",
    summary="OpenSearch 2+ (Amazon OpenSearch Service, self-managed): k-NN plugin plus a sparse keyword field",
    settings=(
        "VECTOR_URL",
        "VECTOR_API_KEY",
        "VECTOR_USERNAME",
        "VECTOR_PASSWORD",
        "VECTOR_INDEX",
        "VECTOR_OPTIONS",
    ),
)
_reg(
    "vector_store",
    "memory",
    f"{_F}:memory_vector_store",
    summary="In-process reference store: tests and offline development only; nothing is persisted",
    dev_only=True,
)

# --- object stores -----------------------------------------------------------------------------------------
_reg(
    "object_store",
    "local",
    f"{_F}:local_object_store",
    summary="A directory on disk (atomic writes, content-addressed)",
    settings=("OBJECT_LOCAL_ROOT",),
)
_reg(
    "object_store",
    "s3",
    f"{_F}:s3_object_store",
    summary="S3, MinIO or any S3-compatible bucket",
    settings=("S3_ENDPOINT_URL", "S3_BUCKET", "S3_ACCESS_KEY", "S3_SECRET_KEY", "S3_REGION"),
)
_reg(
    "object_store",
    "memory",
    f"{_F}:memory_object_store",
    summary="In-process: tests and offline development only",
    dev_only=True,
)

# --- metadata repositories ---------------------------------------------------------------------------------
_reg(
    "metadata_repo",
    "pg",
    f"{_F}:pg_metadata_repo",
    summary="PostgreSQL (sources, documents, sync runs, embedding cache; row-level security)",
    settings=("DATABASE_URL", "MIGRATION_DATABASE_URL", "DB_POOL_SIZE"),
)
_reg(
    "metadata_repo",
    "memory",
    f"{_F}:memory_metadata_repo",
    summary="In-process: tests and offline development only; nothing is persisted",
    dev_only=True,
)
