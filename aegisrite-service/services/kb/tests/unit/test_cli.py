from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest
from typer.testing import CliRunner

from aegis_kb.cli import app
from aegis_kb.config import get_settings

PACK = Path(__file__).resolve().parents[4] / "packs" / "ritesync"
SCHEMAS = PACK.parents[1] / "schemas"
runner = CliRunner()
PRODUCT = str(uuid.UUID("00000000-0000-7000-8000-0000000000a1"))


@pytest.fixture(autouse=True)
def memory_stack(monkeypatch: pytest.MonkeyPatch) -> None:
    """Everything in memory with the fake models: the CLI runs with no containers."""
    for k, v in {
        "ENV": "local",
        "VECTOR_BACKEND": "memory",
        "METADATA_BACKEND": "memory",
        "EMBED_BACKEND": "fake",
        "RERANK_BACKEND": "fake",
        "EMBED_DIM": "64",
        "AUTH_DISABLED": "true",
        "MIN_RELEVANT_PASSAGES": "1",
    }.items():
        monkeypatch.setenv(f"AEGIS_KB_{k}", v)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_export_contracts_check_passes_on_the_committed_files_and_fails_on_an_empty_directory(
    tmp_path: Path,
) -> None:
    ok = runner.invoke(app, ["export-contracts", "--check", "--out", str(SCHEMAS)])
    assert ok.exit_code == 0 and "current" in ok.output
    bad = runner.invoke(app, ["export-contracts", "--check", "--out", str(tmp_path)])
    assert bad.exit_code == 1 and "out of date" in bad.output
    wrote = runner.invoke(app, ["export-contracts", "--out", str(tmp_path)])
    assert wrote.exit_code == 0 and (tmp_path / "openapi" / "kb.json").is_file()


def test_load_pack_indexes_the_ritesync_pack_and_reports_evaluation() -> None:
    res = runner.invoke(app, ["load-pack", str(PACK), "--product-id", PRODUCT, "--eval"])
    assert res.exit_code == 0, res.output
    assert "ritesync-runbooks: {" in res.output and "'indexed': 1" in res.output
    assert "ritesync-catalog: {'indexed': 54} from 54 files" in res.output
    assert "ritesync-fix-history: {'indexed': 16} from 16 files" in res.output  # seeded (story 20)
    report = json.loads(
        res.output[res.output.index('{\n  "questions"') :].split("\n  miss")[0].rsplit("}", 1)[0] + "}"
    )
    assert report["questions"] == 30 and report["unanswerable"] == 4 and report["recall_at_10"] > 0.5
    assert report["similar_cases"] == 6 and report["similar_hit_at_5"] == 1.0


def test_invalid_arguments_are_rejected_clearly() -> None:
    res = runner.invoke(app, ["search", "x", "--product-id", "not-a-uuid"])
    assert res.exit_code != 0 and "not a UUID" in res.output
    assert runner.invoke(app, ["load-pack", str(PACK / "missing"), "--product-id", PRODUCT]).exit_code != 0
    assert runner.invoke(app, ["reindex", "--model", "m"]).exit_code != 0  # --dim is required


def test_search_on_an_empty_index_says_so() -> None:
    res = runner.invoke(app, ["search", "502 bad gateway", "--product-id", PRODUCT])
    assert res.exit_code == 0 and "insufficient_evidence=True" in res.output


def test_settings_check_masks_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AEGIS_KB_JWT_SECRET", "super-secret-value-super-secret-value")
    get_settings.cache_clear()
    res = runner.invoke(app, ["settings-check"])
    assert res.exit_code == 0 and "super-secret-value" not in res.output and '"embed_dim": 64' in res.output


def test_ensure_store_with_memory_backends() -> None:
    res = runner.invoke(app, ["ensure-store"])
    assert res.exit_code == 0 and "vector store ready" in res.output
