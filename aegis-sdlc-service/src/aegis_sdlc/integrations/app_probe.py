"""Is the deployed app answering? Shared by Pre QA (app-down mode) and the deployment checker."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from aegis_sdlc.integrations.app_http import AppProfile, AppRequestRefused, app_request

# the paths probed besides the version URL; any answer below 500 means the app is up
PROBE_PATHS = ("/", "/health", "/healthz")
_SHA = re.compile(r"(?<![0-9a-z])[0-9a-f]{7,40}(?![0-9a-z])")


def version_path(profile: AppProfile, version_url: str) -> str | None:
    """The path of the version URL on the app, or None when it points at another host."""
    if version_url.startswith("/"):
        return version_url
    try:
        parts, app = urlsplit(version_url), urlsplit(profile.url)
    except ValueError:
        return None
    if (parts.scheme, parts.netloc) != (app.scheme, app.netloc):
        return None
    base = app.path.rstrip("/")
    path = parts.path
    if base and path.startswith(base):
        path = path[len(base) :]
    path = path or "/"
    return f"{path}?{parts.query}" if parts.query else path


@dataclass(frozen=True)
class Probe:
    """Whether the deployed app answers. `detail` lists what each probed path did, `version_text` is the body of the
    version URL when it gave one (even a 5xx page can name the commit)."""

    up: bool
    detail: str
    version_text: str | None = None


async def probe_app(profile: AppProfile, http: httpx.AsyncClient) -> Probe:
    """Ask the version URL, `/`, `/health` and `/healthz` once each. The app is up when any of them answers below 500.

    Unreachable (connection refused, timeout) and 5xx are the same here: the app is not serving.
    """
    paths: list[str] = []
    shown = version_path(profile, profile.version_url) if profile.version_url else None
    if shown is not None:
        paths.append(shown)
    paths.extend(p for p in PROBE_PATHS if p not in paths)
    notes: list[str] = []
    version_text: str | None = None
    for path in paths:
        try:
            answer = await app_request(profile, http, "GET", path)
        except AppRequestRefused as refused:
            notes.append(f"GET {path}: {refused}")
            continue
        if path == shown and answer.body.strip():
            version_text = answer.body
        if answer.status < 500:
            return Probe(True, f"GET {path} answered {answer.status}", version_text)
        notes.append(f"GET {path} answered {answer.status}")
    return Probe(False, "; ".join(notes) or "no path could be probed", version_text)


def commit_from_version(text: str | None) -> str | None:
    """The commit a version page shows: the longest 7 to 40 character hex word in it, else None."""
    if not text:
        return None
    found = _SHA.findall(text.lower())
    return max(found, key=len) if found else None
