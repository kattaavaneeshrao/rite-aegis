"""The result collector's script, run for real against a directory standing in for `/src`."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from aegis_sdlc.sandbox import specs
from aegis_sdlc.sandbox.models import ResultFile

pytestmark = pytest.mark.skipif(
    os.name == "nt", reason="the script runs in a Linux container and checks /-paths"
)


def collect(
    root: Path, globs: list[str], max_files: int = 200, max_bytes: int = 5 * 1024 * 1024
) -> list[Any]:
    argv = specs.collect_command(globs, max_files, max_bytes)
    script = argv[2].replace('"/src"', repr(str(root))).replace('"/src/"', repr(f"{root}/"))
    done = subprocess.run(  # noqa: S603 (our own script and interpreter)
        [sys.executable, "-c", script, *argv[3:]], capture_output=True, text=True, check=True
    )
    return list(json.loads(done.stdout))


def test_text_files_stay_text_and_pngs_come_base64(tmp_path: Path) -> None:
    screens = tmp_path / ".sdlc-results" / "screens"
    screens.mkdir(parents=True)
    png = b"\x89PNG\r\n\x1a\n\x00\xff binary"
    (screens / "00.png").write_bytes(png)
    (screens / "manifest.json").write_text('{"ready": true}')

    files = [
        ResultFile.model_validate(f)
        for f in collect(tmp_path, [".sdlc-results/screens/*.png", ".sdlc-results/screens/manifest.json"])
    ]

    by_path = {f.path: f for f in files}
    assert by_path[".sdlc-results/screens/manifest.json"].encoding == "utf-8"
    assert by_path[".sdlc-results/screens/manifest.json"].content == '{"ready": true}'
    shot = by_path[".sdlc-results/screens/00.png"]
    assert shot.encoding == "base64" and base64.b64decode(shot.content) == png


def test_the_byte_budget_counts_the_files_not_their_encoding(tmp_path: Path) -> None:
    (tmp_path / "a.png").write_bytes(b"\x89PNG" + b"a" * 96)
    (tmp_path / "b.png").write_bytes(b"\x89PNG" + b"b" * 96)

    files = collect(tmp_path, ["*.png"], max_bytes=150)

    assert [f["path"] for f in files] == ["a.png"]
