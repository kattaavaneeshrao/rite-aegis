"""An in-memory `RepoFiles` for detection tests."""

from __future__ import annotations


class MemoryFiles:
    """Files by path; directories are implied by the paths and listed with a trailing slash."""

    def __init__(self, files: dict[str, str]) -> None:
        self.files = files

    async def read(self, path: str) -> str | None:
        return self.files.get(path)

    async def list(self, path: str) -> list[str]:
        prefix = f"{path}/" if path else ""
        names: set[str] = set()
        for name in self.files:
            if name.startswith(prefix):
                head, slash, _ = name[len(prefix) :].partition("/")
                names.add(head + slash)
        return sorted(names)
