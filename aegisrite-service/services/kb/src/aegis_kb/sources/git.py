"""Git connector: indexes a *local* clone/mirror of a repository (read-only plumbing commands).

Source code is chunked per function/class (tree-sitter), everything else per heading. The
document id is the file path; `version` is the commit that was indexed and `revision` is the
blob sha, so an unchanged file is skipped without even being read (TRD 7.1: "repo + commit SHA").

Config::

    repo:           /data/repos/ritesync-backend      (inside AEGIS_KB_FS_ALLOWED_ROOTS)
    branch:         main                               (default: HEAD)
    include/exclude: globs (default include: **/*.py, **/*.java, **/*.ts, ... and **/*.md)
    url_template:   https://git.example/x/-/blob/{commit}/{path}
    component_ids_by_glob: {"loader/**": ["loader"]}
    max_file_bytes: 1048576

Only `git ls-tree` and `git cat-file` are ever run, with fixed argument lists (no shell).
"""

from __future__ import annotations

import asyncio
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from aegis_kb.domain import DocFormat, DocType, DocumentRef, RawDocument, Source
from aegis_kb.errors import ConnectorError, ValidationFailed
from aegis_kb.parsing import detect_format
from aegis_kb.sources.base import Listing, glob_match, resolve_allowed_root

_DEFAULT_INCLUDE = [
    "**/*.py",
    "**/*.java",
    "**/*.js",
    "**/*.ts",
    "**/*.tsx",
    "**/*.sql",
    "**/*.md",
    "**/*.yaml",
    "**/*.yml",
]
_DEFAULT_EXCLUDE = [
    "**/node_modules/**",
    "**/dist/**",
    "**/build/**",
    "**/*.min.js",
    "**/package-lock.json",
    "**/.git/**",
]
_BRANCH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/\-]{0,200}$")
_ENTRY = re.compile(r"^(\d+) (\w+) ([0-9a-f]{40,64})\s+(-|\d+)\t(.+)$")


class GitConnector:
    def __init__(self, source: Source, allowed_roots: list[Path]) -> None:
        cfg = source.config
        if "repo" not in cfg:
            raise ValidationFailed("git source needs a 'repo' path")
        self._repo = resolve_allowed_root(str(cfg["repo"]), allowed_roots)
        branch = str(cfg.get("branch", "HEAD"))
        if branch != "HEAD" and not _BRANCH.match(branch):
            raise ValidationFailed("invalid branch name")
        self._branch = branch
        self._include = list(cfg.get("include") or _DEFAULT_INCLUDE)
        self._exclude = list(cfg.get("exclude") or _DEFAULT_EXCLUDE)
        self._url = cfg.get("url_template")
        self._components: dict[str, list[str]] = {
            g: list(v) for g, v in (cfg.get("component_ids_by_glob") or {}).items()
        }
        self._max_bytes = int(cfg.get("max_file_bytes", 1024 * 1024))
        self._commit: str | None = None
        self._commit_time: datetime | None = None

    async def _git(self, *args: str, binary: bool = False) -> bytes:
        proc = await asyncio.create_subprocess_exec(
            "git",
            "-C",
            str(self._repo),
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            # inherit the environment (Windows git needs SYSTEMROOT etc.) but never prompt and
            # ignore system-wide configuration
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1"},
        )
        out, err = await proc.communicate()
        if proc.returncode != 0:
            raise ConnectorError(f"git {args[0]} failed: {err.decode(errors='replace').strip()[:200]}")
        return out

    async def list_documents(self, cursor: dict[str, Any] | None) -> Listing:
        commit = (await self._git("rev-parse", "--verify", f"{self._branch}^{{commit}}")).decode().strip()
        ts = (await self._git("show", "-s", "--format=%ct", commit)).decode().strip()
        self._commit = commit
        self._commit_time = datetime.fromtimestamp(int(ts), UTC)
        out = (await self._git("ls-tree", "-r", "-l", "--full-tree", commit)).decode("utf-8", "replace")
        refs: list[DocumentRef] = []
        for line in out.splitlines():
            m = _ENTRY.match(line)
            if not m or m.group(2) != "blob":
                continue
            path, size = m.group(5), int(m.group(4)) if m.group(4) != "-" else 0
            if (
                size > self._max_bytes
                or not glob_match(path, self._include)
                or glob_match(path, self._exclude)
            ):
                continue
            if detect_format(path, None, b"") is None:
                continue
            refs.append(DocumentRef(external_ref=path, revision=m.group(3), updated_at=self._commit_time))
        return Listing(
            refs=sorted(refs, key=lambda r: r.external_ref), cursor={"commit": commit}, complete=True
        )

    async def fetch(self, ref: DocumentRef) -> RawDocument:
        if not ref.revision:
            raise ConnectorError("git refs carry a blob sha")
        data = await self._git("cat-file", "blob", ref.revision)
        fmt = detect_format(ref.external_ref, None, data[:8]) or DocFormat.TEXT
        commit = self._commit or ""
        return RawDocument(
            external_ref=ref.external_ref,
            content=data,
            format=fmt,
            doc_type=DocType.CODE if fmt is DocFormat.CODE else DocType.MANUAL,
            title=ref.external_ref,
            url=self._url.format(commit=commit, path=ref.external_ref) if self._url else None,
            version=commit[:12] or None,
            revision=ref.revision,
            updated_at=self._commit_time or datetime.now(UTC),
            component_ids=[
                c for g, comps in self._components.items() if glob_match(ref.external_ref, [g]) for c in comps
            ],
        )
