"""`RepoFiles` over a work item's workspace, so detection reads through the same redacting, path-checked tools agents use."""

from __future__ import annotations

from aegis_sdlc.workspace.tools import READ_MAX_LINES, WorkspaceToolError, WorkspaceTools

_ABSENT = frozenset({"not_found", "hidden_path", "is_dir", "symlink", "not_text", "too_big", "bad_path"})
_MAX_CHARS = 1_000_001
"""Detection ignores files over a million characters, so reading stops just past that."""


class WorkspaceRepoFiles:
    """The work tree as detection sees it.

    Args:
        tools: The tools of the work item's workspace.
    """

    def __init__(self, tools: WorkspaceTools) -> None:
        self._tools = tools

    async def read(self, path: str) -> str | None:
        """The whole file (read in slices), or None when it is missing, hidden, a link or not text."""
        parts: list[str] = []
        size = 0
        start = 1
        try:
            while True:
                chunk = await self._tools.read(path, start=start, end=start + READ_MAX_LINES - 1)
                parts.append(chunk.content)
                size += len(chunk.content)
                if (
                    chunk.end >= chunk.total_lines
                    or chunk.end < start
                    or chunk.truncated
                    or size > _MAX_CHARS
                ):
                    return "".join(parts)
                start = chunk.end + 1
        except WorkspaceToolError as exc:
            if exc.code in _ABSENT:
                return None
            raise

    async def list(self, path: str) -> list[str]:
        """The entry names of a directory, directories with a trailing slash; empty when it does not exist."""
        try:
            entries = await self._tools.tree(path, depth=1)
        except WorkspaceToolError as exc:
            if exc.code in _ABSENT:
                return []
            raise
        return sorted(
            f"{entry.path.rsplit('/', 1)[-1]}{'/' if entry.type == 'dir' else ''}" for entry in entries
        )
