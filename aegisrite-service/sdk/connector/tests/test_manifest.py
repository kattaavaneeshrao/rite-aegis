from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from aegis_connector import Capability, ConfigError, Endpoint, Manifest, resolve_egress
from aegis_connector.manifest import EgressRule

SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["url"],
    "additionalProperties": False,
    "properties": {"url": {"type": "string"}, "port": {"type": "integer"}},
}


def manifest_document(**overrides: Any) -> dict[str, Any]:
    document: dict[str, Any] = {
        "id": "loki-tail",
        "version": "1.2.3",
        "publisher": "rite-platform",
        "capabilities": ["logs"],
        "configSchema": SCHEMA,
    }
    document.update(overrides)
    return document


class TestManifest:
    def test_a_minimal_manifest_is_valid(self) -> None:
        manifest = Manifest.model_validate(manifest_document())
        assert manifest.id == "loki-tail"
        assert manifest.capabilities == [Capability.LOGS]
        assert manifest.resources.max_events_per_second == 500
        assert manifest.min_aegis_version == "1.0"

    def test_the_field_names_can_be_used_as_well_as_the_aliases(self) -> None:
        document = manifest_document()
        document["config_schema"] = document.pop("configSchema")
        assert Manifest.model_validate(document).config_schema == SCHEMA

    @pytest.mark.parametrize("version", ["1", "1.2", "v1.2.3", "1.2.3.4", "latest", ""])
    def test_a_version_must_be_semver(self, version: str) -> None:
        with pytest.raises(ValidationError, match="semantic version"):
            Manifest.model_validate(manifest_document(version=version))

    @pytest.mark.parametrize("version", ["0.0.1", "1.2.3-rc.1", "2.0.0+build.5"])
    def test_semver_with_prerelease_and_build_is_valid(self, version: str) -> None:
        assert Manifest.model_validate(manifest_document(version=version)).version == version

    @pytest.mark.parametrize("connector_id", ["Loki", "loki_tail", "1loki", "", "loki tail"])
    def test_the_id_must_be_a_lower_case_slug(self, connector_id: str) -> None:
        with pytest.raises(ValidationError):
            Manifest.model_validate(manifest_document(id=connector_id))

    def test_an_invalid_json_schema_is_rejected(self) -> None:
        with pytest.raises(ValidationError, match="valid JSON Schema"):
            Manifest.model_validate(manifest_document(configSchema={"type": "nonsense"}))

    def test_at_least_one_capability_is_required(self) -> None:
        with pytest.raises(ValidationError):
            Manifest.model_validate(manifest_document(capabilities=[]))

    def test_unknown_fields_are_rejected(self) -> None:
        with pytest.raises(ValidationError):
            Manifest.model_validate(manifest_document(colour="blue"))

    def test_duplicate_secret_slots_are_rejected(self) -> None:
        with pytest.raises(ValidationError, match="unique"):
            Manifest.model_validate(manifest_document(secrets=[{"name": "token"}, {"name": "token"}]))

    def test_duplicate_check_ids_are_rejected(self) -> None:
        with pytest.raises(ValidationError, match="unique"):
            Manifest.model_validate(
                manifest_document(capabilities=["logs", "checks"], checks=[{"id": "ping"}, {"id": "ping"}])
            )

    def test_checks_need_the_checks_capability(self) -> None:
        with pytest.raises(ValidationError, match="'checks' capability"):
            Manifest.model_validate(manifest_document(checks=[{"id": "ping"}]))

    def test_checks_with_the_capability_are_valid(self) -> None:
        manifest = Manifest.model_validate(
            manifest_document(
                capabilities=["logs", "checks"], checks=[{"id": "ping", "description": "is it up"}]
            )
        )
        assert [check.id for check in manifest.checks] == ["ping"]

    def test_secret_slots_default_to_required(self) -> None:
        manifest = Manifest.model_validate(manifest_document(secrets=[{"name": "token"}]))
        assert manifest.secrets[0].required is True


class TestEgressRule:
    def test_a_url_alone_is_valid(self) -> None:
        assert EgressRule(url="https://loki.example").url == "https://loki.example"

    def test_a_host_with_a_port_is_valid(self) -> None:
        assert EgressRule(host="db.example", port=1521).port == 1521

    def test_neither_form_is_rejected(self) -> None:
        with pytest.raises(ValidationError, match="exactly one"):
            EgressRule()

    def test_both_forms_are_rejected(self) -> None:
        with pytest.raises(ValidationError, match="exactly one"):
            EgressRule(url="https://x", host="x")

    def test_a_port_with_a_url_is_rejected(self) -> None:
        with pytest.raises(ValidationError, match="port"):
            EgressRule(url="https://x", port=443)

    @pytest.mark.parametrize("port", [0, 65536])
    def test_the_port_must_be_in_range(self, port: int) -> None:
        with pytest.raises(ValidationError):
            EgressRule(host="x", port=port)


class TestResolveEgress:
    def manifest(self, *rules: dict[str, Any]) -> Manifest:
        return Manifest.model_validate(manifest_document(egress=list(rules)))

    def test_a_templated_url_takes_the_scheme_default_port(self) -> None:
        manifest = self.manifest({"url": "{{config.url}}"})
        assert resolve_egress(manifest, {"url": "https://loki.example/path"}) == [
            Endpoint("loki.example", 443)
        ]

    def test_an_http_url_defaults_to_port_80(self) -> None:
        assert resolve_egress(self.manifest({"url": "{{config.url}}"}), {"url": "http://loki.example"}) == [
            Endpoint("loki.example", 80)
        ]

    def test_an_explicit_port_in_the_url_wins(self) -> None:
        assert resolve_egress(
            self.manifest({"url": "{{config.url}}"}), {"url": "http://loki.example:3100"}
        ) == [Endpoint("loki.example", 3100)]

    def test_a_host_and_port_template(self) -> None:
        manifest = self.manifest({"host": "{{config.database.host}}", "port": 1521})
        assert resolve_egress(manifest, {"database": {"host": "db.example"}}) == [
            Endpoint("db.example", 1521)
        ]

    def test_a_host_without_a_port_has_no_port(self) -> None:
        assert resolve_egress(self.manifest({"host": "kafka.example"}), {}) == [
            Endpoint("kafka.example", None)
        ]

    def test_the_result_is_sorted_and_free_of_duplicates(self) -> None:
        manifest = self.manifest(
            {"host": "b.example", "port": 1},
            {"host": "a.example", "port": 1},
            {"host": "a.example", "port": 1},
        )
        assert resolve_egress(manifest, {}) == [Endpoint("a.example", 1), Endpoint("b.example", 1)]

    def test_a_missing_config_path_is_a_config_error_naming_it(self) -> None:
        with pytest.raises(ConfigError, match=r"config\.url"):
            resolve_egress(self.manifest({"url": "{{config.url}}"}), {})

    def test_a_url_without_a_host_is_a_config_error(self) -> None:
        with pytest.raises(ConfigError, match="no host"):
            resolve_egress(self.manifest({"url": "{{config.url}}"}), {"url": "not a url"})

    def test_a_manifest_without_egress_reaches_nothing(self) -> None:
        assert resolve_egress(self.manifest(), {}) == []

    def test_an_endpoint_prints_as_host_and_port(self) -> None:
        assert str(Endpoint("loki.example", 443)) == "loki.example:443"
        assert str(Endpoint("loki.example", None)) == "loki.example"
