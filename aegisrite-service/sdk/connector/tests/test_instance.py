from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from aegis_connector import ConfigError, Manifest, load_instance, validate_config, with_defaults
from aegis_connector.instance import parse_duration, parse_instance

from .support import instance_document
from .test_manifest import manifest_document

VALID_YAML = """
apiVersion: aegis/v1
kind: ConnectorInstance
metadata:
  id: ritesync-stallion-loki
  product: ritesync
  environment: STALLION_PROD
  componentInstanceId: cmp_7f3
spec:
  type: loki-tail
  schedule: {interval: 2s, maxBackoff: 30s}
  config: {url: "https://loki.example"}
  secrets: {token: "env://RITESYNC_LOKI_TOKEN"}
"""


class TestParseDuration:
    @pytest.mark.parametrize(
        ("text", "seconds"),
        [
            ("500ms", 0.5),
            ("5s", 5.0),
            ("2m", 120.0),
            ("1h", 3600.0),
            ("1.5s", 1.5),
            (7, 7.0),
            (0.25, 0.25),
            (" 3s ", 3.0),
        ],
    )
    def test_valid_durations(self, text: object, seconds: float) -> None:
        assert parse_duration(text) == pytest.approx(seconds)

    @pytest.mark.parametrize("bad", ["5 minutes", "s", "-1s", "", None, True, [], "1d"])
    def test_invalid_durations(self, bad: object) -> None:
        with pytest.raises(ValueError, match="duration"):
            parse_duration(bad)


class TestLoadInstance:
    def test_loads_a_valid_file(self, tmp_path: Path) -> None:
        path = tmp_path / "instance.yaml"
        path.write_text(VALID_YAML, encoding="utf-8")
        instance = load_instance(path)
        assert instance.metadata.id == "ritesync-stallion-loki"
        assert instance.spec.schedule.interval == 2.0
        assert instance.spec.schedule.max_backoff == 30.0
        identity = instance.identity
        assert (identity.source, identity.product, identity.component_instance_id) == (
            "connector/ritesync-stallion-loki",
            "ritesync",
            "cmp_7f3",
        )

    def test_the_schedule_has_defaults(self) -> None:
        instance = parse_instance(instance_document())
        assert instance.spec.schedule.interval == 5.0
        assert instance.spec.schedule.max_backoff == 60.0

    def test_a_missing_file_is_a_config_error(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="cannot read"):
            load_instance(tmp_path / "nope.yaml")

    def test_broken_yaml_is_a_config_error(self, tmp_path: Path) -> None:
        path = tmp_path / "bad.yaml"
        path.write_text("a: [unclosed", encoding="utf-8")
        with pytest.raises(ConfigError, match="not valid YAML"):
            load_instance(path)

    def test_an_empty_file_is_a_config_error(self, tmp_path: Path) -> None:
        path = tmp_path / "empty.yaml"
        path.write_text("", encoding="utf-8")
        with pytest.raises(ConfigError, match="not a valid connector instance"):
            load_instance(path)

    def test_errors_name_the_file_and_the_field(self, tmp_path: Path) -> None:
        document = instance_document()
        document["metadata"]["id"] = "bad id!"
        path = tmp_path / "instance.yaml"
        path.write_text(yaml.safe_dump(document), encoding="utf-8")
        with pytest.raises(ConfigError) as caught:
            load_instance(path)
        assert str(path) in caught.value.message
        assert "metadata.id" in caught.value.message


class TestInstanceValidation:
    @pytest.mark.parametrize(
        ("mutate", "field"),
        [
            (lambda d: d.update(apiVersion="aegis/v2"), "apiVersion"),
            (lambda d: d.update(kind="Other"), "kind"),
            (lambda d: d.update(surprise=1), "surprise"),
            (lambda d: d["spec"].update(type="Bad Type"), "spec.type"),
            (lambda d: d["spec"].update(typo=1), "spec.typo"),
            (lambda d: d["metadata"].update(product=""), "metadata.product"),
            (lambda d: d["spec"].update(schedule={"interval": "soon"}), "spec.schedule.interval"),
            (lambda d: d["spec"].update(schedule={"interval": 0}), "spec.schedule.interval"),
        ],
    )
    def test_invalid_documents_are_rejected_naming_the_field(self, mutate: Any, field: str) -> None:
        document = instance_document()
        mutate(document)
        with pytest.raises(ConfigError) as caught:
            parse_instance(document)
        assert field in caught.value.message

    def test_a_raw_secret_in_the_file_is_refused(self) -> None:
        with pytest.raises(ConfigError, match="never the secret itself"):
            parse_instance(instance_document(secrets={"token": "hunter2"}))

    @pytest.mark.parametrize("reference", ["env://X", "file:///run/secrets/x", "vault://kv/loki#token"])
    def test_references_are_accepted(self, reference: str) -> None:
        assert parse_instance(instance_document(secrets={"token": reference})).spec.secrets == {
            "token": reference
        }


SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["url"],
    "additionalProperties": False,
    "properties": {
        "url": {"type": "string"},
        "batchLimit": {"type": "integer", "minimum": 1, "default": 1000},
        "tls": {
            "type": "object",
            "additionalProperties": False,
            "properties": {"verify": {"type": "boolean", "default": True}},
        },
    },
}


@pytest.fixture
def manifest() -> Manifest:
    return Manifest.model_validate(manifest_document(configSchema=SCHEMA))


class TestWithDefaults:
    def test_fills_a_top_level_default(self, manifest: Manifest) -> None:
        assert with_defaults(manifest, {"url": "u"})["batchLimit"] == 1000

    def test_keeps_explicit_values(self, manifest: Manifest) -> None:
        assert with_defaults(manifest, {"url": "u", "batchLimit": 5})["batchLimit"] == 5

    def test_fills_defaults_inside_a_nested_object_that_is_present(self, manifest: Manifest) -> None:
        assert with_defaults(manifest, {"url": "u", "tls": {}})["tls"] == {"verify": True}

    def test_does_not_invent_a_nested_object_that_is_absent(self, manifest: Manifest) -> None:
        assert "tls" not in with_defaults(manifest, {"url": "u"})

    def test_does_not_modify_its_input(self, manifest: Manifest) -> None:
        original = {"url": "u", "tls": {}}
        with_defaults(manifest, original)
        assert original == {"url": "u", "tls": {}}


class TestValidateConfig:
    def test_a_valid_config_passes(self, manifest: Manifest) -> None:
        validate_config(manifest, {"url": "https://loki.example", "batchLimit": 10})

    def test_every_problem_is_listed_with_its_path(self, manifest: Manifest) -> None:
        with pytest.raises(ConfigError) as caught:
            validate_config(manifest, {"batchLimit": 0, "tls": {"verify": "yes"}, "typo": 1})
        message = caught.value.message
        assert "url" in message  # required
        assert "batchLimit" in message
        assert "tls.verify" in message
        assert "typo" in message
        assert caught.value.hint is not None
