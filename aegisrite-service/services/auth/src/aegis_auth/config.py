"""Settings, read from the environment (and an optional .env file)."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Annotated

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

# The Aegis roles (BRD 5.1), as the backend names them (`UserRole` in backend/app/schemas/auth.py), highest first.
ROLES = ("Admin", "Operator", "CodeOwner")


def _emails(value: object) -> frozenset[str]:
    if isinstance(value, frozenset):
        return value
    if isinstance(value, str):
        return frozenset(p.strip().lower() for p in value.replace(";", ",").split(",") if p.strip())
    return frozenset()


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", populate_by_name=True)

    # --- the Entra app registration (the same one RiteChat uses; add this app's address as a SPA redirect URI)
    azure_tenant_id: str = ""
    azure_client_id: str = ""
    azure_client_secret: SecretStr = SecretStr("")

    allowed_domain: str = "rite.digital"

    # --- who gets which role. NoDecode: plain comma-separated e-mail addresses in the environment, not JSON.
    admin_emails: Annotated[frozenset[str], NoDecode] = Field(default_factory=frozenset)
    operator_emails: Annotated[frozenset[str], NoDecode] = Field(default_factory=frozenset)
    codeowner_emails: Annotated[frozenset[str], NoDecode] = Field(default_factory=frozenset)
    default_role: str = "Operator"  # everyone else at the domain; RBAC beyond the lists comes later

    # --- the access token: must equal the Aegis backend's JWT_SECRET and JWT_ALGORITHM
    jwt_secret: SecretStr = SecretStr("")
    jwt_algorithm: str = "HS256"
    jwt_issuer: str = "aegis-auth"
    access_token_expire_minutes: int = Field(default=60, ge=5)

    secure_cookies: bool = False  # kept for deployments that put this service behind a cookie-aware gateway
    trust_proxy_headers: bool = True
    database_path: Path = Path("./data/auth.db")
    photo_refresh_hours: int = Field(default=12, ge=1)

    graph_base_url: str = "https://graph.microsoft.com/v1.0"
    login_base_url: str = "https://login.microsoftonline.com"
    sign_in_limit_per_minute: int = Field(default=10, ge=1)

    @field_validator("admin_emails", "operator_emails", "codeowner_emails", mode="before")
    @classmethod
    def _split(cls, v: object) -> frozenset[str]:
        return _emails(v)

    @field_validator("default_role")
    @classmethod
    def _role(cls, v: str) -> str:
        if v not in ROLES:
            raise ValueError(f"DEFAULT_ROLE must be one of {ROLES}")
        return v

    @field_validator("allowed_domain")
    @classmethod
    def _domain(cls, v: str) -> str:
        return v.strip().lower().lstrip("@")

    @model_validator(mode="after")
    def _secret_when_configured(self) -> Settings:
        # 32+ characters: an HS256 key must be at least as long as the hash (RFC 7518, section 3.2).
        if self.configured and len(self.jwt_secret.get_secret_value()) < 32:
            raise ValueError("JWT_SECRET is required (at least 32 characters) when Microsoft sign-in is configured")
        return self

    @property
    def configured(self) -> bool:
        """Microsoft sign-in is available only when the app registration is fully described."""
        return bool(self.azure_tenant_id and self.azure_client_id and self.azure_client_secret.get_secret_value())


@lru_cache
def get_settings() -> Settings:
    return Settings()
