"""Service configuration. Every knob is an environment variable prefixed `AEGIS_KB_`.

Defaults follow the TRD (sections 8, 10, 11, 13); anything marked "proposed" there is a default
here, not a hard-coded constant, so the evaluation gate (TRD 10.6) can tune it.

Which embedder, reranker, vector store, object store and metadata repository run is also configuration:
``EMBED_BACKEND``, ``RERANK_BACKEND``, ``VECTOR_BACKEND``, ``OBJECT_BACKEND`` and ``METADATA_BACKEND`` take a
name from the provider registry (``aegis-kb providers`` lists them) or a dotted path ``package.module:Name`` for
a provider that lives in another package. To run this service inside another application under that
application's own variable names, set ``KB_ENV_PREFIX`` (for example ``MYAPP_KB_``) in the real environment
before the first import.
"""

from __future__ import annotations

import json
import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal, Self
from urllib.parse import urlsplit, urlunsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from aegis_kb import providers
from aegis_kb.errors import ProviderError

ENV_PREFIX = os.environ.get("KB_ENV_PREFIX", "AEGIS_KB_")

_SECRET_KEY = re.compile(
    r"key|secret|token|passw|authorization|credential|bearer|signature|header", re.IGNORECASE
)


def mask_url(url: str) -> str:
    """``url`` with the password (and any bare token) of its user-info replaced, for display."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "***"
    if parts.username is None and parts.password is None:
        return url
    host = parts.hostname or ""
    if parts.port:
        host += f":{parts.port}"
    user = f"{parts.username}:***" if parts.password is not None and parts.username else "***"
    return urlunsplit((parts.scheme, f"{user}@{host}", parts.path, parts.query, parts.fragment))


def redact_options(value: Any, *, under_secret_key: bool = False) -> Any:
    """A copy of a ``*_OPTIONS`` JSON value with every string below a credential-looking key replaced."""
    if isinstance(value, dict):
        return {
            k: redact_options(v, under_secret_key=under_secret_key or bool(_SECRET_KEY.search(str(k))))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [redact_options(v, under_secret_key=under_secret_key) for v in value]
    return "***" if under_secret_key and isinstance(value, str) and value else value


class Settings(BaseSettings):
    # env_ignore_empty: Docker Compose passes every variable it knows, empty when unset; an empty value means "not set"
    model_config = SettingsConfigDict(
        env_prefix=ENV_PREFIX, env_file=".env", extra="ignore", env_ignore_empty=True
    )

    env: Literal["local", "dev", "staging", "prod"] = "local"
    log_level: str = "INFO"
    # Modules imported at start-up so the providers they register are available (comma-separated). For parts
    # that live in another package and do not use an entry point.
    plugins: Annotated[list[str], NoDecode] = Field(default_factory=list)

    # --- PostgreSQL (metadata: sources, documents, sync runs, embedding cache) -------------
    metadata_backend: str = "pg"  # pg | memory (local/dev only, nothing is persisted) | a plugin
    database_url: str = "postgresql+asyncpg://aegis_kb:aegis_kb@localhost:5432/aegis"
    migration_database_url: str = "postgresql+asyncpg://aegis:aegis@localhost:5432/aegis"
    db_pool_size: int = 10
    db_statement_timeout_ms: int = 5_000
    # The schema of the metadata tables (aegis_kb.db.tables reads it from the environment at import).
    db_schema: str = "ai"

    # --- vector store: qdrant | pgvector | elasticsearch | opensearch | memory (local/dev only) | a plugin ------
    vector_backend: str = "qdrant"
    # Generic connection settings for a vector database that is a server (elasticsearch, opensearch, a plugin).
    # Qdrant and pgvector keep their own names below. TLS and other knobs go in vector_options.
    vector_url: str | None = None
    vector_api_key: SecretStr | None = None  # sent as the engine's API-key credential
    vector_username: str | None = None  # HTTP basic authentication, when the engine uses it instead of a key
    vector_password: SecretStr | None = None
    vector_index: str = "kb_chunks"  # index-name prefix for engines that name their own indexes
    vector_options: dict[str, Any] = Field(default_factory=dict)  # JSON; extra knobs for a plugin store
    # pgvector uses the same PostgreSQL as the metadata unless pgvector_url names another. It needs the
    # `vector` extension (CREATE EXTENSION vector) and a role allowed to create tables in pgvector_schema.
    pgvector_url: str | None = None
    pgvector_schema: str = "public"
    pgvector_table: str = "kb_chunks"  # physical tables are <pgvector_table>__<generation>
    qdrant_url: str = "http://localhost:6333"
    qdrant_api_key: SecretStr | None = None
    qdrant_collection: str = "kb_chunks"  # an alias; physical collections are versioned
    # Generous: creating the collection applies ~15 payload-index operations in order on the server, which
    # took 6-9 s on a busy laptop; a first start must not fail on that.
    qdrant_timeout_s: float = 30.0
    hnsw_m: int = 16
    hnsw_ef_construct: int = 128
    hnsw_ef_search: int = 100

    # --- embedding / reranker ------------------------------------------------------------------
    # embed_backend: tei | openai (any OpenAI-compatible server) | ollama | cohere | local | fake (dev only)
    embed_backend: str = "tei"
    embed_url: str = "http://localhost:8081"
    embed_api_key: SecretStr | None = None  # the hosted providers (openai, cohere, ...)
    embed_model: str = "BAAI/bge-m3"
    embed_version: int = 1
    embed_dim: int = Field(default=1024, ge=0)  # 0: ask the model once at start-up and use its answer
    # JSON merged into the provider's request, for the knobs one provider has and another does not, for example
    # {"dimensions": 512} (openai), {"input_type": "document"} (voyage), {"keep_alive": "30m"} (ollama).
    embed_options: dict[str, Any] = Field(default_factory=dict)
    embed_query_options: dict[str, Any] = Field(default_factory=dict)  # merged over embed_options for queries
    embed_batch_size: int = Field(default=64, ge=1, le=256)
    embed_query_template: str = "{query}"  # Qwen3-Embedding needs "Instruct: ...\nQuery: {query}"
    embed_timeout_s: float = 60.0
    embed_ingest_concurrency: int = Field(default=2, ge=1)  # ingestion yields to interactive
    embed_interactive_concurrency: int = Field(default=8, ge=1)
    # Off by default: the target servers are CPU-only, where a cross-encoder reranker costs ~1.5-2 s per
    # passage (measured: bge-reranker-v2-m3 on 12 cores). Retrieval then judges relevance by the dense
    # similarity (`min_dense_score`, calibrate it with `aegis-kb calibrate`). Enable it on hardware with a GPU.
    rerank_enabled: bool = False
    # rerank_backend: tei | cohere | jina | voyage | http | local | fake (dev only) | none
    rerank_backend: str = "tei"
    vocabulary_path: Path | None = None  # product vocabulary YAML for query rewriting
    rerank_url: str = "http://localhost:8082"
    rerank_api_key: SecretStr | None = None
    rerank_model: str = "BAAI/bge-reranker-v2-m3"
    rerank_options: dict[str, Any] = Field(default_factory=dict)  # JSON merged into the provider's request
    rerank_timeout_s: float = 15.0
    rerank_batch_size: int = Field(default=32, ge=1, le=256)  # must not exceed TEI's --max-client-batch-size

    # --- object storage for raw documents ---------------------------------------------------
    store_raw: bool = True
    object_backend: str = (
        "local"  # local | s3 (S3, MinIO or any S3-compatible store) | memory (dev) | a plugin
    )
    object_local_root: Path = Path("./.data/objects")
    s3_endpoint_url: str | None = None
    s3_bucket: str = "aegis-kb-raw"
    s3_access_key: SecretStr | None = None
    s3_secret_key: SecretStr | None = None
    s3_region: str = "us-east-1"

    # --- chunking (TRD 10.1) ----------------------------------------------------------------
    chunk_min_tokens: int = 400
    chunk_max_tokens: int = 800
    chunk_overlap_ratio: float = 0.15

    # --- redaction / quarantine (TRD 8.2 step 4) ---------------------------------------------
    quarantine_high_findings: int = 5
    max_document_bytes: int = 25 * 1024 * 1024
    # JSON bodies (records, search, sources); refused before they are read (api/guard.py).
    max_request_bytes: int = 8 * 1024 * 1024

    # --- retrieval (TRD 10.3) -----------------------------------------------------------------
    retrieve_vector_top_k: int = 50
    retrieve_keyword_top_k: int = 50
    rrf_k: int = 60
    candidate_limit: int = 60
    top_k_ask: int = 8
    top_k_fix: int = 12
    min_relevant_passages: int = 2
    min_rerank_score: float = 0.30
    min_dense_score: float = 0.45  # relevance bar when the reranker is unavailable
    max_chunks_per_document: int = 3
    context_token_budget: int = 16_000
    similar_key_weight: float = 0.6
    similar_vector_weight: float = 0.4

    # --- ingestion workers ----------------------------------------------------------------------
    sync_concurrency: int = Field(default=4, ge=1)
    max_attempts: int = Field(default=5, ge=1)
    worker_poll_seconds: float = 2.0
    worker_heartbeat_seconds: float = Field(default=10.0, gt=0)
    worker_stale_after_seconds: float = 60.0
    fs_allowed_roots: list[Path] = Field(default_factory=list)

    # --- authn / authz ---------------------------------------------------------------------
    auth_disabled: bool = False  # honoured only when env == "local"
    jwt_algorithm: Literal["HS256", "RS256", "ES256"] = "HS256"
    jwt_secret: SecretStr | None = None
    jwt_public_key: str | None = None
    jwt_audience: str = "aegis-kb"
    jwt_issuer: str = "aegis-api"
    webhook_secret: SecretStr | None = None

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.chunk_min_tokens >= self.chunk_max_tokens:
            raise ValueError("chunk_min_tokens must be below chunk_max_tokens")
        if not 0.0 <= self.chunk_overlap_ratio < 0.5:
            raise ValueError("chunk_overlap_ratio must be in [0, 0.5)")
        if self.worker_heartbeat_seconds >= self.worker_stale_after_seconds:
            raise ValueError(
                "worker_heartbeat_seconds must be below worker_stale_after_seconds, or every running sync looks stale"
            )
        if self.auth_disabled and self.env != "local":
            raise ValueError(f"auth_disabled is only allowed when {ENV_PREFIX}ENV=local")
        if not self.auth_disabled:
            if self.jwt_algorithm == "HS256" and self.jwt_secret is None and self.env != "local":
                raise ValueError(f"{ENV_PREFIX}JWT_SECRET is required")
            if self.jwt_algorithm != "HS256" and not self.jwt_public_key:
                raise ValueError(f"{ENV_PREFIX}JWT_PUBLIC_KEY is required for asymmetric algorithms")
        try:
            providers.load_plugins(self.plugins)
            for kind, name in self.selected_providers().items():
                prov = providers.get(kind, name)
                if prov.dev_only and self.env not in ("local", "dev"):
                    raise ProviderError(
                        f"the {prov.name} {kind.replace('_', ' ')} is for local/dev only "
                        f"({ENV_PREFIX}{providers.SELECTOR[kind]}, {ENV_PREFIX}ENV={self.env})"
                    )
        except ProviderError as exc:
            raise ValueError(exc.detail) from exc
        if "embed_dim" not in self.model_fields_set and self.embed_backend.strip().lower() not in (
            "tei",
            "fake",
        ):
            # 1024 is TEI's bge-m3 default. Any other provider serves a model of unknown size until asked.
            self.embed_dim = 0
        if self.jwt_secret is not None:
            # in every environment, local included: .env.example ships this value, so anyone who has read it could sign a token
            secret = self.jwt_secret.get_secret_value().strip().lower()
            if secret.startswith("change-me") or secret.startswith("<"):
                raise ValueError(
                    f"{ENV_PREFIX}JWT_SECRET is still the placeholder from an example file: anyone who has read the "
                    "example could sign a token. Generate a real one (openssl rand -hex 32)"
                )
        if self.rerank_enabled and self.rerank_backend.strip().lower() == "none":
            raise ValueError(f"{ENV_PREFIX}RERANK_ENABLED is true but {ENV_PREFIX}RERANK_BACKEND is none")
        return self

    @field_validator("embed_query_template")
    @classmethod
    def _template_newlines(cls, v: str) -> str:
        """``Instruct: ...\\nQuery: {query}`` in a .env file or a Compose file reaches us with a literal backslash and
        an n; the instruction-tuned models these templates are for expect a real line break."""
        return v.replace("\\n", "\n")

    @field_validator("db_schema")
    @classmethod
    def _schema_matches_the_tables(cls, v: str) -> str:
        """The tables are defined once, at import, from the process environment; a different value here (a .env file
        the import did not see, or a test override) would point queries and migrations at different schemas."""
        from aegis_kb.db.tables import SCHEMA, check_schema

        check_schema(v)
        if v != SCHEMA:
            raise ValueError(
                f"{ENV_PREFIX}DB_SCHEMA is {v!r} here but the tables use {SCHEMA!r}: set {ENV_PREFIX}DB_SCHEMA in the "
                "process environment (not only in a .env file)"
            )
        return v

    @field_validator("plugins", mode="before")
    @classmethod
    def _split_plugins(cls, v: object) -> object:
        if isinstance(v, str):
            return [p.strip() for p in v.split(",") if p.strip()]
        return v

    def redacted(self) -> dict[str, Any]:
        """The settings for display: secrets are masked (``SecretStr``), passwords inside connection URLs are
        masked, and so is any string below a credential-looking key of a ``*_options`` JSON."""
        data: dict[str, Any] = json.loads(self.model_dump_json())
        for name, value in list(data.items()):
            if name.endswith("_url") and isinstance(value, str):
                data[name] = mask_url(value)
            elif name.endswith("_options"):
                data[name] = redact_options(value)
        return data

    def selected_providers(self) -> dict[providers.Kind, str]:
        """The provider name chosen for each pluggable part."""
        return {
            "embedder": self.embed_backend,
            "reranker": self.rerank_backend,
            "vector_store": self.vector_backend,
            "object_store": self.object_backend,
            "metadata_repo": self.metadata_backend,
        }


@lru_cache
def get_settings() -> Settings:
    return Settings()
