"""The SDK conformance suite run against loki-tail, plus a check that it plugs into the SDK CLI."""

from __future__ import annotations

from pathlib import Path
from typing import Any, ClassVar

import pytest
import yaml
from aegis_connector import Connector, cli, registry
from aegis_connector.testing import ConformanceSuite

from aegis_connector_loki import LokiTailConnector

from .fake_loki import NOW, NS, FakeLoki
from .test_connector import Clock


def populated_fake() -> FakeLoki:
    fake = FakeLoki(token="tok-abc-123")
    for i in range(7):
        fake.add(NOW - (120 - i * 10) * NS, f"line {i}", app="demo", env="LOCAL_STACK")
    return fake


class TestLokiTailConformsToTheSdk(ConformanceSuite):
    connector_class = LokiTailConnector
    valid_config: ClassVar[dict[str, Any]] = {
        "url": "http://loki.test",
        "selector": '{app="demo"}',
        "auth": "bearer",
        "batchLimit": 3,  # small, so the cursor tests really page
    }
    secrets: ClassVar[dict[str, str]] = {"token": "tok-abc-123"}

    def new_connector(self) -> Connector:
        return LokiTailConnector(transport=populated_fake().transport(), clock=Clock())


class TestPlugsIntoTheSdk:
    def test_the_installed_entry_point_registers_the_type(self) -> None:
        assert "loki-tail" in registry.available()
        assert registry.load("loki-tail") is LokiTailConnector

    def test_the_cli_can_validate_an_instance_file_without_any_code_change(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("RITESYNC_LOKI_TOKEN", "do-not-print-me")
        path = tmp_path / "ritesync-loki.yaml"
        path.write_text(
            yaml.safe_dump(
                {
                    "apiVersion": "aegis/v1",
                    "kind": "ConnectorInstance",
                    "metadata": {
                        "id": "ritesync-stallion-loki",
                        "product": "ritesync",
                        "environment": "STALLION_PROD",
                    },
                    "spec": {
                        "type": "loki-tail",
                        "config": {
                            "url": "https://loki.ritesync.example",
                            "selector": '{app="extractor"}',
                            "auth": "bearer",
                            "tenant": "ritesync",
                        },
                        "secrets": {"token": "env://RITESYNC_LOKI_TOKEN"},
                    },
                }
            ),
            encoding="utf-8",
        )
        assert cli.main(["validate", str(path)]) == 0
        out = capsys.readouterr().out
        assert "ritesync-stallion-loki (loki-tail 0.1.0) is valid" in out
        assert "will reach: loki.ritesync.example:443" in out
        assert "do-not-print-me" not in out

    def test_the_shipped_example_instance_file_stays_valid(self, capsys: pytest.CaptureFixture[str]) -> None:
        example = Path(__file__).resolve().parent.parent / "examples" / "instance.example.yaml"
        assert cli.main(["validate", str(example)]) == 0
        assert "is valid" in capsys.readouterr().out

    def test_the_cli_reports_a_typo_in_the_config_with_the_field_name(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        path = tmp_path / "typo.yaml"
        path.write_text(
            yaml.safe_dump(
                {
                    "apiVersion": "aegis/v1",
                    "kind": "ConnectorInstance",
                    "metadata": {"id": "x", "product": "p", "environment": "E"},
                    "spec": {"type": "loki-tail", "config": {"url": "https://loki.example", "selectr": "{}"}},
                }
            ),
            encoding="utf-8",
        )
        assert cli.main(["validate", str(path)]) == 2
        err = capsys.readouterr().err
        assert "selectr" in err
        assert "selector" in err  # the missing required field
