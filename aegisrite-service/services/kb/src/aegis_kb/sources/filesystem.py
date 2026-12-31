"""Filesystem connector: a directory tree of runbooks, manuals, exports and READMEs.

Config (all optional except ``root``)::

    root:                  /data/knowledge/ritesync      (must be inside AEGIS_KB_FS_ALLOWED_ROOTS)
    include:               ["**/*.md", "**/*.pdf"]       (default: every supported format)
    exclude:               ["**/drafts/**"]
    default_doc_type:      runbook | manual | ...         (default: runbook)
    doc_type_by_glob:      {"manuals/**": "manual"}
    component_ids_by_glob: {"fusion/**": ["fusion-bip"]}
    max_file_bytes:        26214400
"""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from aegis_kb.domain import DocFormat, DocType, DocumentRef, RawDocument, Source
from aegis_kb.errors import ConnectorError, NotFound, ValidationFailed
from aegis_kb.parsing import detect_format
from aegis_kb.sources.base import Listing, glob_match, resolve_allowed_root

_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", ".idea", ".vscode"}
# Formats a filesystem source reads (source code and structured records come from other kinds)
_TEXT_FORMATS = {
    DocFormat.MARKDOWN,
    DocFormat.HTML,
    DocFormat.PDF,
    DocFormat.DOCX,
    DocFormat.LATEX,
    DocFormat.TEXT,
}


class FilesystemConnector:
    def __init__(self, source: Source, allowed_roots: list[Path]) -> None:
        cfg = source.config
        if "root" not in cfg:
            raise ValidationFailed("filesystem source needs a 'root'")
        self._root = resolve_allowed_root(str(cfg["root"]), allowed_roots)
        self._include: list[str] = list(cfg.get("include") or [])
        self._exclude: list[str] = list(cfg.get("exclude") or [])
        try:
            self._default_type = DocType(cfg.get("default_doc_type", DocType.RUNBOOK.value))
            self._type_by_glob = {g: DocType(t) for g, t in (cfg.get("doc_type_by_glob") or {}).items()}
        except ValueError as exc:
            raise ValidationFailed(f"invalid doc type in source config: {exc}") from exc
        self._components: dict[str, list[str]] = {
            g: list(v) for g, v in (cfg.get("component_ids_by_glob") or {}).items()
        }
        self._max_bytes = int(cfg.get("max_file_bytes", 25 * 1024 * 1024))

    # ------------------------------------------------------------------ listing

    async def list_documents(self, cursor: dict[str, Any] | None) -> Listing:
        refs = await asyncio.to_thread(self._scan)
        return Listing(refs=refs, cursor=None, complete=True)

    def _scan(self) -> list[DocumentRef]:
        refs: list[DocumentRef] = []
        for dirpath, dirnames, filenames in os.walk(self._root, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
            for name in sorted(filenames):
                path = Path(dirpath) / name
                rel = path.relative_to(self._root).as_posix()
                if not self._wanted(rel):
                    continue
                try:
                    if path.is_symlink() and self._root not in path.resolve().parents:
                        continue  # a symlink must not lead outside the root
                    st = path.stat()
                except OSError:
                    continue
                if st.st_size > self._max_bytes or not path.is_file():
                    continue
                if detect_format(name, None, b"") not in _TEXT_FORMATS:
                    continue
                refs.append(
                    DocumentRef(
                        external_ref=rel,
                        revision=f"{st.st_mtime_ns}:{st.st_size}",
                        updated_at=datetime.fromtimestamp(st.st_mtime, UTC),
                    )
                )
        return refs

    def _wanted(self, rel: str) -> bool:
        if self._include and not glob_match(rel, self._include):
            return False
        return not (self._exclude and glob_match(rel, self._exclude))

    # ------------------------------------------------------------------ fetching

    async def fetch(self, ref: DocumentRef) -> RawDocument:
        path = (self._root / ref.external_ref).resolve()
        if self._root not in path.parents:
            raise ConnectorError("path escapes the source root")
        try:
            data = await asyncio.to_thread(path.read_bytes)
            st = await asyncio.to_thread(path.stat)
        except FileNotFoundError as exc:
            raise NotFound(f"{ref.external_ref} disappeared during the sync") from exc
        except OSError as exc:
            raise ConnectorError(f"cannot read {ref.external_ref}: {type(exc).__name__}") from exc
        fmt = detect_format(path.name, None, data[:8])
        if fmt is None or fmt not in _TEXT_FORMATS:
            raise ConnectorError(f"unsupported file type: {ref.external_ref}")
        return RawDocument(
            external_ref=ref.external_ref,
            content=data,
            format=fmt,
            doc_type=self._doc_type(ref.external_ref),
            title=None,  # the parser derives it from the document itself
            url=None,
            version=ref.revision,
            revision=ref.revision,
            updated_at=datetime.fromtimestamp(st.st_mtime, UTC),
            component_ids=self._components_for(ref.external_ref),
        )

    def _doc_type(self, rel: str) -> DocType:
        for g, t in self._type_by_glob.items():
            if glob_match(rel, [g]):
                return t
        return self._default_type

    def _components_for(self, rel: str) -> list[str]:
        out: list[str] = []
        for g, comps in self._components.items():
            if glob_match(rel, [g]):
                out.extend(c for c in comps if c not in out)
        return out
