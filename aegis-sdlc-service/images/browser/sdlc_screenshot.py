#!/usr/bin/env python3
"""sdlc-screenshot: open pages of an app on loopback in headless Chromium and save one PNG per page.

    sdlc-screenshot --base-url http://127.0.0.1:4173 --out DIR [--ready-timeout 120] [--page-timeout 30] -- /a /b

Waits until the app answers at its base URL, then writes DIR/00.png, DIR/01.png, ... (the viewport, 1280x800) and
always DIR/manifest.json: {"ready": bool, "error": str|null, "pages": [{path, file, status, title, error}]}.
It runs in the tester's container, which has no network: only the base URL's origin is loaded, every other
request is aborted. Exit code 0 once the manifest is written (pages may still have failed), 2 on bad arguments.
"""

from __future__ import annotations

import argparse
import json
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

VIEWPORT = {"width": 1280, "height": 800}
TEXT_MAX = 300


def _origin(url: str) -> tuple[str, str]:
    parts = urlsplit(url)
    return parts.scheme, parts.netloc


def wait_ready(base_url: str, timeout_s: float, interval_s: float = 1.0) -> str | None:
    """None once the app answers at its base URL (any HTTP status counts), else why it did not."""
    deadline = time.monotonic() + timeout_s
    last = "no answer"
    while True:
        try:
            with urllib.request.urlopen(base_url + "/", timeout=5):  # noqa: S310 (a loopback http URL by contract)
                return None
        except urllib.error.HTTPError:
            return None
        except (urllib.error.URLError, OSError) as exc:
            last = str(exc)[:TEXT_MAX]
        if time.monotonic() >= deadline:
            return f"no answer at {base_url} within {timeout_s:g} s ({last})"
        time.sleep(interval_s)


def _first_line(exc: BaseException) -> str:
    return (str(exc).strip().splitlines() or [type(exc).__name__])[0][:TEXT_MAX]


def capture(base_url: str, out: Path, paths: list[str], page_timeout_s: float) -> list[dict[str, Any]]:
    """Screenshot each path; one entry per path, in order."""
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import sync_playwright

    origin = _origin(base_url)
    pages: list[dict[str, Any]] = []
    with sync_playwright() as playwright:
        # the container is the sandbox: no user namespaces and no capabilities, so Chromium's own sandbox cannot start
        browser = playwright.chromium.launch(chromium_sandbox=False)
        context = browser.new_context(viewport=VIEWPORT, service_workers="block")
        context.route(
            "**/*",
            lambda route: route.continue_() if _origin(route.request.url) == origin else route.abort(),
        )
        for ordinal, path in enumerate(paths):
            entry: dict[str, Any] = {"path": path, "file": None, "status": None, "title": None, "error": None}
            page = context.new_page()
            try:
                response = page.goto(base_url + path, wait_until="networkidle", timeout=page_timeout_s * 1000)
                entry["status"] = None if response is None else response.status
            except PlaywrightError as exc:
                entry["error"] = _first_line(exc)
            try:
                entry["title"] = page.title()[:TEXT_MAX]
                name = f"{ordinal:02d}.png"
                page.screenshot(path=str(out / name), full_page=False, timeout=page_timeout_s * 1000)
                entry["file"] = name
            except PlaywrightError as exc:
                entry["error"] = entry["error"] or _first_line(exc)
            page.close()
            pages.append(entry)
        browser.close()
    return pages


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sdlc-screenshot", description=__doc__.splitlines()[0])
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--ready-timeout", type=float, default=120.0)
    parser.add_argument("--page-timeout", type=float, default=30.0)
    parser.add_argument("paths", nargs="+")
    args = parser.parse_args(argv)
    base_url = args.base_url.rstrip("/")
    if urlsplit(base_url).scheme not in ("http", "https") or not all(p.startswith("/") for p in args.paths):
        parser.error("--base-url must be an http(s) URL and every path must start with /")
    out: Path = args.out
    out.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {"ready": False, "error": None, "pages": []}
    manifest["error"] = wait_ready(base_url, args.ready_timeout)
    if manifest["error"] is None:
        manifest["ready"] = True
        try:
            manifest["pages"] = capture(base_url, out, args.paths, args.page_timeout)
        except Exception as exc:
            manifest["error"] = f"the browser failed: {_first_line(exc)}"
    (out / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
