"""`sdlc-screenshot` (images/browser): the parts that need no browser. The browser itself runs in the image only."""

from __future__ import annotations

import importlib.util
import json
import socket
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "images" / "browser" / "sdlc_screenshot.py"


@pytest.fixture(scope="module")
def tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location("sdlc_screenshot", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


class _NotFound(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_error(404)

    def log_message(self, *args: Any) -> None:
        pass


@pytest.fixture
def app() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _NotFound)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def test_any_http_answer_counts_as_ready(tool: ModuleType, app: str) -> None:
    assert tool.wait_ready(app, 2.0) is None


def test_no_answer_within_the_timeout_says_so(tool: ModuleType) -> None:
    url = f"http://127.0.0.1:{free_port()}"

    why = tool.wait_ready(url, 0.2, interval_s=0.05)

    assert why is not None and why.startswith(f"no answer at {url} within 0.2 s")


def test_an_app_that_never_starts_still_leaves_a_manifest(tool: ModuleType, tmp_path: Path) -> None:
    url = f"http://127.0.0.1:{free_port()}"

    code = tool.main(
        ["--base-url", url, "--out", str(tmp_path), "--ready-timeout", "0.2", "--", "/", "/orders"]
    )

    manifest = json.loads((tmp_path / "manifest.json").read_text())
    assert code == 0
    assert manifest["ready"] is False and manifest["pages"] == []
    assert manifest["error"].startswith(f"no answer at {url}")


def test_a_browser_that_cannot_start_is_written_in_the_manifest(
    tool: ModuleType, app: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: Any) -> list[dict[str, Any]]:
        raise RuntimeError("Executable doesn't exist at /ms-playwright/chromium\nmore detail")

    monkeypatch.setattr(tool, "capture", broken)

    code = tool.main(["--base-url", app + "/", "--out", str(tmp_path / "out"), "--", "/"])

    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text())
    assert code == 0
    assert manifest == {
        "ready": True,
        "error": "the browser failed: Executable doesn't exist at /ms-playwright/chromium",
        "pages": [],
    }


@pytest.mark.parametrize(
    "argv",
    [
        ["--base-url", "ftp://127.0.0.1:1", "--out", "x", "--", "/"],
        ["--base-url", "http://127.0.0.1:1", "--out", "x", "--", "orders"],
        ["--base-url", "http://127.0.0.1:1", "--out", "x"],
    ],
)
def test_bad_arguments_exit_2(tool: ModuleType, argv: list[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        tool.main(argv)
    assert raised.value.code == 2
