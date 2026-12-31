"""Gateway configuration, read from environment variables prefixed `PUBLIC_API_`."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All runtime settings. Every field can be set as `PUBLIC_API_<FIELD_NAME>`."""

    model_config = SettingsConfigDict(env_prefix="PUBLIC_API_", extra="ignore")

    service_id: str = "public-api"
    signing_key_file: Path
    signing_key_id: str = "public-api-1"
    # other public keys to publish next to the signing key (a JWKS file): the next key before a rotation, the
    # previous one after it, so tokens signed with either verify while receivers' caches catch up
    extra_jwks_file: Path | None = None

    aegis_base_url: str
    aegis_jwks_url: str
    aegis_client_id: str = "aegis"
    aegis_events_url: str

    sdlc_base_url: str
    sdlc_jwks_url: str
    sdlc_service_id: str = "aegis-sdlc"

    clock_skew_seconds: int = 30
    token_lifetime_seconds: int = 60
    # callers' key sets: reused this long, fetched again at most this often for a key id not in them (a rotation),
    # and served this long past their time when the caller's key set cannot be fetched
    jwks_cache_seconds: int = Field(default=300, ge=0)
    jwks_refetch_seconds: int = Field(default=30, ge=0)
    jwks_stale_seconds: int = Field(default=3600, ge=0)
    # tokens may name the request's method and path (`htm`, `htu`); when they do, they must match. True: they must.
    require_request_binding: bool = False

    redis_url: str = "redis://localhost:6379/0"
    repositories_file: Path | None = None
    daily_pr_limit: int = 20
    # requests per minute one caller (one issuer) may make
    rate_limit_per_minute: int = Field(default=600, ge=1)
    max_body_bytes: int = 1_048_576
    max_llm_body_bytes: int = 4_194_304
    # the largest answer an upstream may give through the gateway
    max_response_bytes: int = Field(default=8_388_608, ge=1024)

    # logs: one JSON object per line (for a log store) or text (for a person at a terminal)
    log_level: str = "INFO"
    log_format: Literal["json", "text"] = "json"
    # `GET /metrics` for the operators' scraper, with `Authorization: Bearer <this>`. Unset: no metrics route.
    metrics_token: SecretStr | None = None

    # The OpenAPI contract (contracts/sdlc-service.v1.yaml) shown in Swagger UI at /docs. Unset: no docs page.
    openapi_file: Path | None = None

    @field_validator("metrics_token", mode="before")
    @classmethod
    def _metrics_token(cls, value: object) -> object:
        """Empty is unset (no metrics route); a set token is at least 16 characters."""
        text = value.get_secret_value() if isinstance(value, SecretStr) else value
        if isinstance(text, str) and not text.strip():
            return None
        if isinstance(text, str) and len(text.strip()) < 16:
            raise ValueError("the metrics token must be at least 16 characters")
        return value


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide settings, read once from the environment."""
    return Settings()
