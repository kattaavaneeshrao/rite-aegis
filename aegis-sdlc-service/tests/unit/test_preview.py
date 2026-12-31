"""The preview profile, the run that screenshots the app, and how its results are read."""

from __future__ import annotations

import base64
import hashlib
import json
from typing import Any

import pytest
from pydantic import ValidationError

from aegis_sdlc.sandbox.models import ResultFile, RunStatus
from aegis_sdlc.workspace.preview import (
    MAX_PNG_BYTES,
    PNG_SIGNATURE,
    PreviewProfile,
    preview_request,
    screens_of,
)

PNG = PNG_SIGNATURE + b"\x00\x00\x00\rIHDR-a-tiny-fake-image"
GOOD: dict[str, Any] = {
    "image": "browser",
    "install": "npm ci",
    "start": "npm run preview -- --port 4173",
    "url": "http://127.0.0.1:4173/",
    "paths": ["/", "/orders"],
}


def profile(**overrides: Any) -> PreviewProfile:
    return PreviewProfile.model_validate({**GOOD, **overrides})


def manifest(*pages: dict[str, Any], ready: bool = True, error: str | None = None) -> ResultFile:
    body = {"ready": ready, "error": error, "pages": list(pages)}
    return ResultFile(path=".sdlc-results/screens/manifest.json", content=json.dumps(body))


def png_file(name: str, data: bytes = PNG) -> ResultFile:
    return ResultFile(
        path=f".sdlc-results/screens/{name}", content=base64.b64encode(data).decode(), encoding="base64"
    )


def finished(*files: ResultFile, **fields: Any) -> RunStatus:
    return RunStatus(status="finished", phase="done", exit_code=0, result_files=list(files), **fields)


def test_a_good_profile_keeps_only_the_origin_of_the_url() -> None:
    assert profile().url == "http://127.0.0.1:4173"
    assert profile(url="http://localhost:3000").url == "http://localhost:3000"


@pytest.mark.parametrize(
    "url",
    [
        "https://127.0.0.1:4173",  # loopback inside the container is plain http
        "http://app.acme.test:4173",  # the container has no network: only loopback answers
        "http://127.0.0.1",  # the port must be named
        "http://127.0.0.1:4173/shop",
        "http://user:pw@127.0.0.1:4173",
        "http://127.0.0.1:4173/?a=1",
        "http://127.0.0.1:notaport",
    ],
)
def test_the_url_must_be_a_loopback_origin(url: str) -> None:
    with pytest.raises(ValidationError):
        profile(url=url)


@pytest.mark.parametrize(
    "paths",
    [
        [],
        ["orders"],
        ["//evil.test/x"],
        ["/a/../b"],
        ["/a b"],
        ["/a\\b"],
        ["/http://x"],
        ["/", "/"],
        ["/1", "/2", "/3", "/4", "/5", "/6"],
        ["/" + "a" * 200],
    ],
)
def test_paths_are_plain_distinct_and_at_most_five(paths: list[str]) -> None:
    with pytest.raises(ValidationError):
        profile(paths=paths)


def test_commands_cannot_hold_nul_and_unknown_fields_are_refused() -> None:
    with pytest.raises(ValidationError):
        profile(start="npm start\x00")
    with pytest.raises(ValidationError):
        profile(network="host")


def test_the_request_starts_the_app_in_the_background_and_screenshots_each_path() -> None:
    request = preview_request(profile(paths=["/", "/orders?tab='open'"]), "work", 300)

    assert (request.side, request.image, request.install, request.timeout_s) == (
        "work",
        "browser",
        "npm ci",
        300,
    )
    assert request.result_globs == [".sdlc-results/screens/*.png", ".sdlc-results/screens/manifest.json"]
    assert request.test.startswith(
        "mkdir -p /src/.sdlc-results/screens && { npm run preview -- --port 4173 ; }"
    )
    assert "> /src/.sdlc-results/screens/app.log 2>&1 & sdlc-screenshot --base-url http://127.0.0.1:4173" in (
        request.test
    )
    # each path is one shell word, whatever it holds
    assert request.test.endswith("-- / '/orders?tab='\"'\"'open'\"'\"''")


def test_each_page_gets_its_png_hash_status_and_title() -> None:
    other = PNG + b"-other"
    status = finished(
        manifest(
            {"path": "/", "file": "00.png", "status": 200, "title": "Shop", "error": None},
            {"path": "/orders", "file": "01.png", "status": 500, "title": "Oops", "error": None},
        ),
        png_file("00.png"),
        png_file("01.png", other),
    )

    first, second = screens_of(profile(), status)

    assert (first.ordinal, first.path, first.png, first.page_status, first.title) == (
        0,
        "/",
        PNG,
        200,
        "Shop",
    )
    assert first.sha256 == hashlib.sha256(PNG).hexdigest() and first.error is None
    assert (second.ordinal, second.path, second.png, second.page_status) == (1, "/orders", other, 500)


def test_a_page_without_a_collected_png_says_why() -> None:
    status = finished(
        manifest(
            {"path": "/", "file": "00.png", "status": 200},
            {"path": "/orders", "file": None, "error": "Timeout 30000ms exceeded"},
        )
    )

    first, second = screens_of(profile(), status)

    assert first.png is None and first.error is not None and "not collected" in first.error
    assert second.png is None and second.error == "Timeout 30000ms exceeded"


@pytest.mark.parametrize(
    ("file", "why"),
    [
        (ResultFile(path=".sdlc-results/screens/00.png", content="not base64!", encoding="base64"), "base64"),
        (png_file("00.png", b"GIF89a"), "not a PNG"),
        (png_file("00.png", PNG_SIGNATURE + b"x" * MAX_PNG_BYTES), "not a PNG"),
        (ResultFile(path=".sdlc-results/screens/00.png", content="text"), "not collected"),
    ],
)
def test_a_collected_file_that_is_not_a_png_is_refused(file: ResultFile, why: str) -> None:
    status = finished(
        manifest({"path": "/", "file": "00.png"}, {"path": "/orders", "file": "../x.png"}), file
    )

    first, second = screens_of(profile(), status)

    assert first.png is None and first.error is not None and why in first.error
    assert second.png is None and second.error == "the screenshot tool named no file"


def test_a_page_the_tool_did_not_report_is_marked() -> None:
    _, second = screens_of(profile(), finished(manifest({"path": "/", "file": "00.png"}), png_file("00.png")))

    assert second.error == "the screenshot tool skipped this page"


@pytest.mark.parametrize(
    ("status", "why"),
    [
        (
            finished(manifest(ready=False, error="no answer at http://127.0.0.1:4173")),
            "the app did not start",
        ),
        (finished(), "left no manifest (exit code 0)"),
        (finished(timed_out=True), "left no manifest (the run timed out)"),
        (finished(ResultFile(path=".sdlc-results/screens/manifest.json", content="{")), "not valid"),
        (RunStatus(status="finished", phase="install", install_exit_code=1), "installing the app failed"),
        (RunStatus(status="finished", phase="install", timed_out=True), "installing the app timed out"),
        (RunStatus(status="finished", phase="done", error="image not found"), "could not run the preview"),
    ],
)
def test_a_run_that_took_no_screenshots_marks_every_page(status: RunStatus, why: str) -> None:
    screens = screens_of(profile(), status)

    assert [s.path for s in screens] == ["/", "/orders"]
    assert all(s.png is None and s.error is not None and why in s.error for s in screens)
