"""Screenshots of the app built from a work tree: a repository's preview profile, the run that takes them, its results.

A repository opts in with `aegis-sdlc repo set-preview`. After the tester passes a change, it starts the app from
base and from the change inside the test container (no network: the app and the browser talk over loopback), opens
each configured page in headless Chromium (`sdlc-screenshot`, in the `browser` run image built from
`images/browser`) and collects one PNG per page. Screenshots are evidence for people; they never change the
tester's verdict.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
import shlex
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from aegis_sdlc.sandbox.models import RunRequest, RunStatus
from aegis_sdlc.workspace.detect import RESULTS_DIR

SCREENS_DIR = f"{RESULTS_DIR}/screens"
# result globs are relative to /src
_SCREENS_REL = SCREENS_DIR.removeprefix("/src/")
MANIFEST = "manifest.json"
MAX_PAGES = 5
# the collector carries at most 5 MiB per run in all; one viewport screenshot is far below this
MAX_PNG_BYTES = 2 * 1024 * 1024
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost"})
_CONTROL = re.compile(r"[\x00-\x20\x7f]")
_FILE = re.compile(r"[0-9]{2}\.png")
_TEXT_MAX = 500

type Side = Literal["base", "work"]


class PreviewProfile(BaseModel):
    """How to start a repository's app in the sandbox and which pages to screenshot; set with `repo set-preview`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    # a key of SDLC_SANDBOX_IMAGES whose image has the app's runtime and `sdlc-screenshot` (images/browser)
    image: str = Field(pattern=r"^[a-z0-9][a-z0-9_.-]{0,63}$")
    # run in the install container (package mirrors only), for example `npm ci`
    install: str | None = Field(default=None, max_length=10_000)
    # run in the background in the test container (no network), for example `npm run preview -- --port 4173`
    start: str = Field(min_length=1, max_length=10_000)
    # where the started app answers inside the container: http on loopback with a port
    url: str
    paths: list[str] = Field(min_length=1, max_length=MAX_PAGES)

    @field_validator("install", "start")
    @classmethod
    def _no_nul(cls, value: str | None) -> str | None:
        if value is not None and "\x00" in value:
            raise ValueError("commands cannot contain NUL")
        return value

    @field_validator("url")
    @classmethod
    def _loopback_url(cls, value: str) -> str:
        parts = urlsplit(value)
        try:
            port = parts.port
        except ValueError:
            port = None
        if parts.scheme != "http" or parts.hostname not in _LOCAL_HOSTS or port is None:
            raise ValueError("the url must be http://127.0.0.1:<port> or http://localhost:<port>")
        if parts.username or parts.password or parts.query or parts.fragment or parts.path not in ("", "/"):
            raise ValueError("the url is the app's origin only: no user, path, query or fragment")
        return f"http://{parts.hostname}:{port}"

    @field_validator("paths")
    @classmethod
    def _plain_paths(cls, value: list[str]) -> list[str]:
        for path in value:
            if not path.startswith("/") or path.startswith("//") or len(path) > 200:
                raise ValueError("each path starts with a single / and is at most 200 characters")
            if ".." in path.split("/") or "://" in path or "\\" in path or _CONTROL.search(path):
                raise ValueError("a path must not hold .., ://, a backslash, a space or a control character")
        if len(set(value)) != len(value):
            raise ValueError("the paths must be distinct")
        return value


def preview_request(profile: PreviewProfile, side: Side, timeout_s: int) -> RunRequest:
    """The sandbox run that starts the app from one side of the workspace and screenshots its pages."""
    pages = " ".join(shlex.quote(path) for path in profile.paths)
    test = (
        f"mkdir -p {SCREENS_DIR} && {{ {profile.start} ; }} > {SCREENS_DIR}/app.log 2>&1 & "
        f"sdlc-screenshot --base-url {shlex.quote(profile.url)} --out {SCREENS_DIR} -- {pages}"
    )
    return RunRequest(
        side=side,
        image=profile.image,
        install=profile.install,
        test=test,
        timeout_s=timeout_s,
        result_globs=[f"{_SCREENS_REL}/*.png", f"{_SCREENS_REL}/{MANIFEST}"],
    )


@dataclass(frozen=True)
class Screen:
    """One page of one side: its PNG, or why there is none."""

    ordinal: int
    path: str
    png: bytes | None
    sha256: str | None
    page_status: int | None
    title: str | None
    error: str | None


class _Page(BaseModel):
    model_config = ConfigDict(extra="ignore")

    path: str
    file: str | None = None
    status: int | None = None
    title: str | None = None
    error: str | None = None


class _Manifest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    ready: bool
    error: str | None = None
    pages: list[_Page] = Field(default_factory=list)


def _clip(text: str | None) -> str | None:
    return None if text is None else text[:_TEXT_MAX]


def unavailable(profile: PreviewProfile, why: str) -> list[Screen]:
    return [Screen(i, path, None, None, None, None, why) for i, path in enumerate(profile.paths)]


def _png(status: RunStatus, file: str | None) -> tuple[bytes | None, str | None]:
    """The page's PNG from the collected files, or why it is missing."""
    if file is None or not _FILE.fullmatch(file):
        return None, "the screenshot tool named no file"
    found = next((f for f in status.result_files if f.path == f"{_SCREENS_REL}/{file}"), None)
    if found is None or found.encoding != "base64":
        return None, "the screenshot was not collected (over the size limit, or not written)"
    try:
        data = base64.b64decode(found.content, validate=True)
    except (binascii.Error, ValueError):
        return None, "the collected screenshot is not valid base64"
    if not data.startswith(PNG_SIGNATURE) or len(data) > MAX_PNG_BYTES:
        return None, "the collected file is not a PNG of at most 2 MiB"
    return data, None


def screens_of(profile: PreviewProfile, status: RunStatus) -> list[Screen]:
    """One `Screen` per configured page, in order, from a finished preview run."""
    if status.error:
        return unavailable(profile, f"the sandbox could not run the preview: {_clip(status.error)}")
    if status.phase == "install":
        why = "timed out" if status.timed_out else f"failed with exit code {status.install_exit_code}"
        return unavailable(profile, f"installing the app {why}")
    manifest_file = next((f for f in status.result_files if f.path == f"{_SCREENS_REL}/{MANIFEST}"), None)
    if manifest_file is None:
        why = "the run timed out" if status.timed_out else f"exit code {status.exit_code}"
        return unavailable(profile, f"the screenshot tool left no manifest ({why})")
    try:
        manifest = _Manifest.model_validate(json.loads(manifest_file.content))
    except (ValueError, ValidationError):
        return unavailable(profile, "the screenshot tool's manifest is not valid")
    if not manifest.ready:
        return unavailable(
            profile, f"the app did not start: {_clip(manifest.error) or 'no answer at its url'}"
        )
    by_path = {page.path: page for page in manifest.pages}
    screens: list[Screen] = []
    for ordinal, path in enumerate(profile.paths):
        page = by_path.get(path)
        if page is None:
            screens.append(
                Screen(ordinal, path, None, None, None, None, "the screenshot tool skipped this page")
            )
            continue
        png, missing = _png(status, page.file)
        screens.append(
            Screen(
                ordinal=ordinal,
                path=path,
                png=png,
                sha256=None if png is None else hashlib.sha256(png).hexdigest(),
                page_status=page.status,
                title=_clip(page.title),
                error=_clip(page.error) if png is not None else (_clip(page.error) or missing),
            )
        )
    return screens
