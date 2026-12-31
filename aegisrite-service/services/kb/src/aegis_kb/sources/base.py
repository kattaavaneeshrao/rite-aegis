"""Knowledge connector contract (TRD 9.6: `list_documents(cursor)` / `fetch(doc_id)`).

A connector only *reads* a source and yields raw documents; parsing, redaction, chunking and
indexing are the pipeline's job, identical for every source.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path
from typing import Any, Protocol

from aegis_kb.domain import DocumentRef, RawDocument
from aegis_kb.errors import ValidationFailed


@dataclass
class Listing:
    refs: list[DocumentRef]
    cursor: dict[str, Any] | None = None  # persisted on the source after a successful sync
    complete: bool = True  # True: `refs` is every current document, so absent ones are tombstoned
    deleted: list[str] = field(default_factory=list)  # explicit deletions (incremental sources)


class KnowledgeConnector(Protocol):
    async def list_documents(self, cursor: dict[str, Any] | None) -> Listing: ...

    async def fetch(self, ref: DocumentRef) -> RawDocument: ...


def glob_match(path: str, patterns: list[str]) -> bool:
    """fnmatch-style globs where `**/` also matches zero directories, and `*` crosses `/`."""
    return any(fnmatch(path, p) or (p.startswith("**/") and fnmatch(path, p[3:])) for p in patterns)


def resolve_allowed_root(root: str, allowed: list[Path]) -> Path:
    """Source config comes from users; it may only point inside operator-approved directories."""
    if not allowed:
        raise ValidationFailed(
            "no filesystem roots are enabled on this deployment (AEGIS_KB_FS_ALLOWED_ROOTS)"
        )
    p = Path(root).resolve()
    for a in allowed:
        ar = a.resolve()
        if p == ar or ar in p.parents:
            if not p.is_dir():
                raise ValidationFailed(f"source root {root!r} is not a directory")
            return p
    raise ValidationFailed(f"source root {root!r} is outside the allowed directories")
