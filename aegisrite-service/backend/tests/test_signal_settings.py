"""Settings from .env: Aegis's own infrastructure and behaviour only. Log sources come from each
environment's saved System Map (story M-04) and models from the console (story M-05)."""

import re
from pathlib import Path

import pytest

EXAMPLE = Path(__file__).resolve().parents[2] / ".env.example"


def test_the_committed_example_names_no_log_source() -> None:
    """Loki and its environments are set on the System Map now, and nothing replays."""
    text = EXAMPLE.read_text(encoding="utf-8")
    keys = re.findall(r"^([A-Z][A-Z0-9_]*)=", text, flags=re.MULTILINE)
    stale = [
        k
        for k in keys
        if k in ("SIGNAL_PRODUCTS", "SIGNALS_POLL_SECONDS", "SIGNALS_REPLAY_ENVIRONMENT")
        or k.endswith(("_LOKI_ENVIRONMENTS", "_REPLAY_LEARNED_ENVIRONMENT"))
        or "_LOKI_" in k
        or (k.endswith("_GRAFANA_URL") and k != "GRAFANA_URL")
    ]
    assert stale == []


def test_the_committed_example_names_no_model() -> None:
    """Models are set up in the console and linked to agents (story M-05); only how outages are
    handled stays in .env."""
    text = EXAMPLE.read_text(encoding="utf-8")
    keys = re.findall(r"^([A-Z][A-Z0-9_]*)=", text, flags=re.MULTILINE)
    assert [k for k in keys if k.startswith("LLM_")] == [
        "LLM_BREAKER_FAILURES",
        "LLM_BREAKER_SECONDS",
    ]
    assert "SETTINGS_SOURCE" not in keys


def _production(**changes: object) -> dict[str, object]:
    """Production settings that pass, except what a test changes (review S1-04)."""
    import secrets

    values: dict[str, object] = {
        "app_env": "production",
        "sign_in_methods": ["password", "microsoft"],
        "entra_tenant_id": "tenant",
        "entra_client_id": "client",
        "entra_client_secret": "entra-client-value",
        "entra_redirect_uri": "https://aegis.rite.digital/auth/callback",
        "session_secret": secrets.token_urlsafe(32),
        "kb_jwt_secret": secrets.token_urlsafe(32),
        "postgres_password": secrets.token_urlsafe(16),
        "admin_initial_password": secrets.token_urlsafe(16),
    }
    return values | changes


def test_production_with_real_secrets_is_accepted() -> None:
    from app.core.config import Settings

    assert Settings(**_production()).is_production  # type: ignore[arg-type]


def test_signing_in_with_microsoft_needs_its_settings() -> None:
    from app.core.config import Settings

    with pytest.raises(ValueError, match="ENTRA_CLIENT_ID"):
        Settings(**_production(entra_client_id=""))  # type: ignore[arg-type]
    # Password sign-in alone doesn't.
    assert Settings(**_production(sign_in_methods=["password"], entra_client_id=""))  # type: ignore[arg-type]


def test_production_refuses_the_example_secrets() -> None:
    """Copied from .env.example, every one of these is publicly known."""
    from app.core.config import Settings

    example = {
        "session_secret": "dev_insecure_session_secret_change_me_0123456789",
        "kb_jwt_secret": "change-me-to-a-random-string-of-32-or-more",
        "postgres_password": "aegis_dev_secret",
        "admin_initial_password": "change-me-at-first-sign-in",
    }
    with pytest.raises(ValueError) as refused:
        Settings(**_production(**example))  # type: ignore[arg-type]
    for name in example:
        assert name.upper() in str(refused.value)


def test_a_short_session_secret_or_first_password_is_refused_everywhere() -> None:
    from app.core.config import Settings

    with pytest.raises(ValueError, match="session_secret"):
        Settings(session_secret="short")  # type: ignore[call-arg]
    with pytest.raises(ValueError, match="admin_initial_password"):
        Settings(admin_initial_password="short")  # type: ignore[call-arg]
