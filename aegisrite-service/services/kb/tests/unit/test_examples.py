"""The documented examples must keep working: they are what another team copies first."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from aegis_kb.config import get_settings

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


async def test_the_library_quickstart_runs_on_the_in_memory_stack(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for k, v in {
        "VECTOR_BACKEND": "memory",
        "METADATA_BACKEND": "memory",
        "OBJECT_BACKEND": "memory",
        "EMBED_BACKEND": "fake",
        "EMBED_DIM": "64",
        "AUTH_DISABLED": "true",
    }.items():
        monkeypatch.setenv(f"AEGIS_KB_{k}", v)
    get_settings.cache_clear()
    spec = importlib.util.spec_from_file_location("library_quickstart", EXAMPLES / "library_quickstart.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    try:
        await module.main()
    finally:
        get_settings.cache_clear()
    out = capsys.readouterr().out
    assert "ingest: indexed" in out
    assert "insufficient evidence: True" in out  # a tiny corpus must not be passed off as an answer
    assert "outsider sees 0 passages" in out  # the ACL held
    assert "Staging runbook" in out  # the weak-match listing found the document
