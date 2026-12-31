"""The Coder's complete edit set: SEARCH/REPLACE blocks turned into the exact edits the policy takes.

`propose` always replaces the previous proposal and is checked against base, so the set only grows within
a run and is proposed whole each time. Blocks are matched against what the agent can see (credentials
hidden), in the same order the policy will apply them, so an edit that matches here matches there.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from aegis_sdlc.agents.coder.blocks import Block, EditBlockError, locate
from aegis_sdlc.workspace import policy
from aegis_sdlc.workspace.models import CreateEdit, DeleteEdit, Edit, ReplaceEdit
from aegis_sdlc.workspace.tools import WorkspaceToolError, WorkspaceTools

_WINDOW_PAGES = 200
_MAX_WIDEN = 3


class PlanScopeError(EditBlockError):
    """An edit to a file the plan does not name."""


@dataclass
class _Snapshot:
    edits: list[Edit]
    state: dict[str, str | None]


@dataclass
class EditSet:
    """Edits accepted so far plus the text of every touched file after them.

    Args:
        tools: The workspace tools (reads files; the work tree equals base for every file not touched here).
        allowed: Paths the plan names; empty means no restriction.
    """

    tools: WorkspaceTools
    allowed: tuple[str, ...] = ()
    edits: list[Edit] = field(default_factory=list)
    _state: dict[str, str | None] = field(default_factory=dict)

    def snapshot(self) -> _Snapshot:
        """Remember the set so a refused proposal can be undone."""
        return _Snapshot(list(self.edits), dict(self._state))

    def restore(self, snap: _Snapshot) -> None:
        """Go back to a snapshot."""
        self.edits = list(snap.edits)
        self._state = dict(snap.state)

    @property
    def paths(self) -> list[str]:
        """Every path the set changes, sorted."""
        return sorted({edit.path for edit in self.edits})

    def _permitted(self, path: str, *, create: bool) -> bool:
        if not self.allowed or path in self.allowed:
            return True
        # a new test file for the fix is always allowed (the plan names source files, not tests)
        if create and policy.has_test_file_shape(path) and not policy.is_test_infrastructure(path):
            return True
        if not create:
            return False
        parent = path.rpartition("/")[0]
        return any(a.rpartition("/")[0] == parent for a in self.allowed)

    async def _current(self, path: str) -> str | None:
        if path in self._state:
            return self._state[path]
        text = await self._read_whole(path)
        self._state[path] = text
        return text

    async def _read_whole(self, path: str) -> str | None:
        parts: list[str] = []
        start = 1
        for _ in range(_WINDOW_PAGES):
            try:
                got = await self.tools.read(path, start, start + 1999)
            except WorkspaceToolError as exc:
                if exc.code == "not_found":
                    return None
                raise EditBlockError(f"{path}: {exc.message}") from None
            if got.truncated and got.end < got.total_lines:
                raise EditBlockError(f"{path} is too large to edit")
            parts.append(got.content)
            if got.end >= got.total_lines:
                return "".join(parts).replace("\r\n", "\n")
            start = got.end + 1
        raise EditBlockError(f"{path} is too large to edit")

    async def apply(self, blocks: list[Block], deletes: list[str]) -> None:
        """Add blocks and deletions to the set, all or nothing.

        Raises:
            EditBlockError: A path is refused, a block does not match, or matches twice. Nothing was added.
        """
        snap = self.snapshot()
        try:
            for block in blocks:
                await self._block(block)
            for name in deletes:
                await self._delete(name)
        except (EditBlockError, WorkspaceToolError) as exc:
            self.restore(snap)
            if isinstance(exc, WorkspaceToolError):
                raise EditBlockError(exc.message) from None
            raise

    def _path(self, raw: str) -> str:
        try:
            return policy.normalize_path(raw)
        except policy.PathError as exc:
            raise EditBlockError(f"{raw!r}: {exc}") from None

    async def _block(self, block: Block) -> None:
        path = self._path(block.path)
        current = await self._current(path)
        if not block.search.strip():
            if current is not None:
                raise EditBlockError(f"{path} already exists; give a SEARCH part to change it")
            self._check_plan(path, create=True)
            self.edits.append(CreateEdit(path=path, content=block.replace))
            self._state[path] = block.replace
            return
        if current is None:
            raise EditBlockError(f"{path} does not exist; to create it leave the SEARCH part empty")
        self._check_plan(path, create=False)
        found = locate(current, block.search, block.replace)
        old, new = found.old, found.new
        # a block that matches whole lines can still occur inside a longer line elsewhere; widen it upward
        lines = current.splitlines(keepends=True)
        start = found.start
        for _ in range(_MAX_WIDEN):
            if current.count(old) == 1:
                break
            if start == 0:
                raise EditBlockError(f"the SEARCH part in {path} is not unique; add surrounding lines")
            start -= 1
            old, new = lines[start] + old, lines[start] + new
        else:
            if current.count(old) != 1:
                raise EditBlockError(f"the SEARCH part in {path} is not unique; add surrounding lines")
        if old == new:
            return
        self.edits.append(ReplaceEdit(path=path, old=old, new=new))
        self._state[path] = current.replace(old, new, 1)

    async def _delete(self, raw: str) -> None:
        path = self._path(raw)
        if await self._current(path) is None:
            raise EditBlockError(f"{path} does not exist")
        self._check_plan(path, create=False)
        self.edits.append(DeleteEdit(path=path))
        self._state[path] = None

    def _check_plan(self, path: str, *, create: bool) -> None:
        if not self._permitted(path, create=create):
            raise PlanScopeError(
                f"{path} is not one of the files the plan names ({', '.join(self.allowed)}). "
                "If the fix needs it, use the ask action and say why."
            )
