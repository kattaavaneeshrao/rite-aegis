from __future__ import annotations

import pytest

from aegis_auth.config import Settings


def clear(monkeypatch: pytest.MonkeyPatch) -> None:
    for k in (
        "AZURE_TENANT_ID",
        "AZURE_CLIENT_ID",
        "AZURE_CLIENT_SECRET",
        "JWT_SECRET",
        "DEFAULT_ROLE",
        "ADMIN_EMAILS",
        "OPERATOR_EMAILS",
        "CODEOWNER_EMAILS",
    ):
        monkeypatch.delenv(k, raising=False)


def test_role_lists_are_read_from_plain_comma_separated_environment_values(monkeypatch: pytest.MonkeyPatch) -> None:
    clear(monkeypatch)
    monkeypatch.setenv("ADMIN_EMAILS", " Boss@Rite.Digital ; second@rite.digital,")
    monkeypatch.setenv("OPERATOR_EMAILS", "")
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    assert s.admin_emails == {"boss@rite.digital", "second@rite.digital"}
    assert s.operator_emails == frozenset() and s.codeowner_emails == frozenset()


def test_a_default_role_outside_the_aegis_roles_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    clear(monkeypatch)
    monkeypatch.setenv("DEFAULT_ROLE", "SuperUser")
    with pytest.raises(ValueError, match="DEFAULT_ROLE"):
        Settings(_env_file=None)  # type: ignore[call-arg]


def test_the_domain_is_normalised(monkeypatch: pytest.MonkeyPatch) -> None:
    clear(monkeypatch)
    monkeypatch.setenv("ALLOWED_DOMAIN", "@Rite.Digital ")
    assert Settings(_env_file=None).allowed_domain == "rite.digital"  # type: ignore[call-arg]


def test_the_service_is_only_configured_with_all_three_azure_values(monkeypatch: pytest.MonkeyPatch) -> None:
    clear(monkeypatch)
    assert Settings(_env_file=None).configured is False  # type: ignore[call-arg]
    monkeypatch.setenv("AZURE_TENANT_ID", "t")
    monkeypatch.setenv("AZURE_CLIENT_ID", "c")
    assert Settings(_env_file=None).configured is False  # type: ignore[call-arg]
    monkeypatch.setenv("AZURE_CLIENT_SECRET", "s")
    monkeypatch.setenv("JWT_SECRET", "x" * 32)
    assert Settings(_env_file=None).configured is True  # type: ignore[call-arg]


def test_a_configured_service_refuses_to_start_without_a_real_jwt_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tokens signed with an empty or short secret could be forged: never start like that."""
    clear(monkeypatch)
    monkeypatch.setenv("AZURE_TENANT_ID", "t")
    monkeypatch.setenv("AZURE_CLIENT_ID", "c")
    monkeypatch.setenv("AZURE_CLIENT_SECRET", "s")
    with pytest.raises(ValueError, match="JWT_SECRET"):
        Settings(_env_file=None)  # type: ignore[call-arg]
    monkeypatch.setenv("JWT_SECRET", "short")
    with pytest.raises(ValueError, match="JWT_SECRET"):
        Settings(_env_file=None)  # type: ignore[call-arg]
    monkeypatch.setenv("JWT_SECRET", "x" * 31)  # below RFC 7518's 256 bits for HS256
    with pytest.raises(ValueError, match="JWT_SECRET"):
        Settings(_env_file=None)  # type: ignore[call-arg]
