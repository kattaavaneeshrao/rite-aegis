from __future__ import annotations

from pathlib import Path

import pytest

from aegis_connector import ConfigError, Manifest, SchemeSecretResolver
from aegis_connector.secrets import EnvSecretResolver, FileSecretResolver, resolve_secrets, split_reference

from .test_manifest import manifest_document


def manifest_with(*slots: dict[str, object]) -> Manifest:
    return Manifest.model_validate(manifest_document(secrets=list(slots)))


class TestSplitReference:
    def test_splits_scheme_and_rest(self) -> None:
        assert split_reference("env://TOKEN") == ("env", "TOKEN")
        assert split_reference("file:///run/secrets/x") == ("file", "/run/secrets/x")

    @pytest.mark.parametrize("bad", ["hunter2", "env:TOKEN", "://x", "env://", ""])
    def test_a_non_reference_is_refused(self, bad: str) -> None:
        with pytest.raises(ConfigError, match="reference"):
            split_reference(bad)


class TestEnvSecretResolver:
    def test_reads_a_variable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("AEGIS_TEST_TOKEN", "s3cret")
        assert EnvSecretResolver().resolve("env://AEGIS_TEST_TOKEN") == "s3cret"

    def test_a_missing_variable_names_it_and_hints(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("AEGIS_TEST_MISSING", raising=False)
        with pytest.raises(ConfigError) as caught:
            EnvSecretResolver().resolve("env://AEGIS_TEST_MISSING")
        assert "AEGIS_TEST_MISSING" in caught.value.message
        assert caught.value.hint is not None

    def test_an_empty_variable_counts_as_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("AEGIS_TEST_EMPTY", "")
        with pytest.raises(ConfigError, match="not set or is empty"):
            EnvSecretResolver().resolve("env://AEGIS_TEST_EMPTY")


class TestFileSecretResolver:
    def test_reads_and_trims_a_file(self, tmp_path: Path) -> None:
        path = tmp_path / "token"
        path.write_text("  s3cret\n", encoding="utf-8")
        assert FileSecretResolver().resolve(f"file://{path}") == "s3cret"

    def test_a_missing_file_is_a_config_error(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="cannot read"):
            FileSecretResolver().resolve(f"file://{tmp_path / 'nope'}")

    def test_an_empty_file_is_a_config_error(self, tmp_path: Path) -> None:
        path = tmp_path / "empty"
        path.write_text("\n", encoding="utf-8")
        with pytest.raises(ConfigError, match="empty"):
            FileSecretResolver().resolve(f"file://{path}")


class TestSchemeSecretResolver:
    def test_dispatches_by_scheme(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("AEGIS_TEST_TOKEN", "from-env")
        assert SchemeSecretResolver().resolve("env://AEGIS_TEST_TOKEN") == "from-env"

    def test_an_unknown_scheme_lists_the_supported_ones(self) -> None:
        with pytest.raises(ConfigError) as caught:
            SchemeSecretResolver().resolve("vault://kv/x")
        assert "vault://" in caught.value.message
        assert caught.value.hint is not None
        assert "env://" in caught.value.hint
        assert "file://" in caught.value.hint

    def test_a_vault_resolver_can_be_plugged_in(self) -> None:
        class FakeVault:
            def resolve(self, reference: str) -> str:
                return f"resolved:{reference}"

        resolver = SchemeSecretResolver({"vault": FakeVault()})
        assert resolver.resolve("vault://kv/x") == "resolved:vault://kv/x"


class FixedResolver:
    def __init__(self, values: dict[str, str]) -> None:
        self._values = values

    def resolve(self, reference: str) -> str:
        if reference not in self._values:
            raise ConfigError(f"nothing for {reference}", hint="set it")
        return self._values[reference]


class TestResolveSecrets:
    def test_resolves_the_given_slots(self) -> None:
        manifest = manifest_with({"name": "token"}, {"name": "user", "required": False})
        result = resolve_secrets(
            manifest, {"token": "ref:t", "user": "ref:u"}, FixedResolver({"ref:t": "T", "ref:u": "U"})
        )
        assert result == {"token": "T", "user": "U"}

    def test_an_optional_slot_may_be_left_out(self) -> None:
        manifest = manifest_with({"name": "token"}, {"name": "user", "required": False})
        assert resolve_secrets(manifest, {"token": "ref:t"}, FixedResolver({"ref:t": "T"})) == {"token": "T"}

    def test_a_required_slot_must_be_given(self) -> None:
        with pytest.raises(ConfigError) as caught:
            resolve_secrets(manifest_with({"name": "token"}), {}, FixedResolver({}))
        assert "token" in caught.value.message
        assert caught.value.hint is not None
        assert "secrets.token" in caught.value.hint

    def test_an_unknown_slot_lists_the_known_ones(self) -> None:
        with pytest.raises(ConfigError) as caught:
            resolve_secrets(manifest_with({"name": "token"}), {"tokn": "ref"}, FixedResolver({}))
        assert "tokn" in caught.value.message
        assert caught.value.hint is not None
        assert "token" in caught.value.hint

    def test_a_failure_names_the_slot_and_keeps_the_hint(self) -> None:
        with pytest.raises(ConfigError) as caught:
            resolve_secrets(manifest_with({"name": "token"}), {"token": "ref:x"}, FixedResolver({}))
        assert caught.value.message.startswith("secret 'token':")
        assert caught.value.hint == "set it"

    def test_a_manifest_without_slots_resolves_nothing(self) -> None:
        assert resolve_secrets(manifest_with(), {}, FixedResolver({})) == {}

    def test_secret_values_never_appear_in_error_messages(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("AEGIS_TEST_TOKEN", "super-secret-value")
        manifest = manifest_with({"name": "token"}, {"name": "other"})
        with pytest.raises(ConfigError) as caught:
            resolve_secrets(manifest, {"token": "env://AEGIS_TEST_TOKEN"}, SchemeSecretResolver())
        assert "super-secret-value" not in caught.value.message
        assert "super-secret-value" not in (caught.value.hint or "")
