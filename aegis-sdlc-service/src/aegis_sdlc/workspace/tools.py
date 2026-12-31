"""The toolset agents get over a work item's workspace.

Every rule is enforced here, on the worker: paths are normalised and checked before anything is sent,
tool output is redacted and capped on the way back, and a proposal is evaluated in full before a single
byte reaches the work tree. The container CLI only reads and writes files.
"""

from __future__ import annotations

import contextlib
import fnmatch
import json
import re
import uuid
from collections.abc import AsyncIterator, Sequence
from typing import Protocol

from pydantic import BaseModel, ValidationError

from aegis_sdlc.sandbox.client import SandboxClient
from aegis_sdlc.sandbox.models import ExecResult
from aegis_sdlc.workspace import policy
from aegis_sdlc.workspace.models import (
    Edit,
    EditScope,
    FileChange,
    GrepHit,
    PolicyFinding,
    ProposalResult,
    ReadResult,
    RepoPolicy,
    RevisionRecord,
    TreeEntry,
)
from aegis_sdlc.workspace.syntax import check_syntax

READ_MAX_LINES = 2000
READ_MAX_BYTES = 300_000
GREP_MAX_HITS = 200
# the CLI is asked for more hits than are returned, so what redaction drops cannot shorten the answer
_GREP_RAW_HITS = 1000
_GREP_MAX_FILES = 100
_WHOLE_FILE_BYTES = 2 * 1024 * 1024
_HIT_TEXT_CHARS = 300
# `(a+)+`: the worker runs the pattern over lines the agent chose, so the classic runaway shape is refused
_RUNAWAY = re.compile(r"\((?:[^()\\]|\\.)*[+*](?:[^()\\]|\\.)*\)\s*(?:[+*]|\{\d)")
TREE_MAX_ENTRIES = 1000
SUMMARY_MAX_CHARS = 2000
_MESSAGE_CHARS = 300
_LISTING_LIMIT = 20_000


class WorkspaceToolError(Exception):
    """A tool call that could not be carried out (a refused path, a missing file, a CLI failure).

    Args:
        code: Stable code: `bad_path`, `hidden_path`, `not_found`, `symlink`, `not_text`, `too_big`,
            `bad_args`, `bad_output`, `write_mismatch` or another code the CLI reports.
        message: Safe to show to an agent.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class RevisionStore(Protocol):
    """Where accepted proposals are recorded."""

    async def record(
        self, *, summary: str, files: list[FileChange], diff: str, findings: list[PolicyFinding]
    ) -> int:
        """Store a revision and return its number."""
        ...

    async def list_all(self) -> list[RevisionRecord]:
        """Every revision, oldest first."""
        ...


class _TreeOut(BaseModel):
    entries: list[TreeEntry]
    truncated: bool


class _ReadOut(BaseModel):
    path: str
    start: int
    end: int
    total_lines: int
    content: str
    truncated: bool


class _GrepOut(BaseModel):
    hits: list[GrepHit]
    truncated: bool


class _StatOut(BaseModel):
    path: str
    type: str
    size: int


class _DiffOut(BaseModel):
    files: list[FileChange]
    diff: str
    truncated: bool


class _CliError(BaseModel):
    code: str
    message: str


class WorkspaceTools:
    """List, read, search, propose edits to, diff and reset one workspace.

    Args:
        client: The sandbox plane.
        workspace_id: The workspace (the work item's id).
        repo: The repository's policy (extra protected paths, size caps).
        revisions: Where accepted proposals are recorded; without one nothing is recorded.
        carried: Test files an earlier stage (QA) already got accepted and that must stay in the work tree. A
            `coder` proposal is built on base plus these files: it cannot edit or delete them, and they are
            not lost when the proposal replaces the previous one. Each must be a test file the policy lets QA
            add (not hidden, not protected); anything else is refused when the files are read.
    """

    def __init__(
        self,
        client: SandboxClient,
        workspace_id: uuid.UUID,
        repo: RepoPolicy,
        revisions: RevisionStore | None = None,
        carried: Sequence[str] = (),
    ) -> None:
        self._client = client
        self._id = workspace_id
        self._repo = repo
        self._revisions = revisions
        self._carried = tuple(dict.fromkeys(carried))

    async def tree(self, path: str = "", depth: int = 2) -> list[TreeEntry]:
        """List files and directories under `path`, never hidden ones.

        Raises:
            WorkspaceToolError: The path is refused or does not exist.
        """
        normal = self._readable(path, allow_root=True)
        out = await self._call(
            _TreeOut,
            "tree",
            [f"--path={normal}", f"--depth={max(1, min(depth, 20))}", f"--limit={_LISTING_LIMIT}"],
        )
        return [entry for entry in out.entries if not policy.is_hidden(entry.path)][:TREE_MAX_ENTRIES]

    async def read(self, path: str, start: int = 1, end: int | None = None) -> ReadResult:
        """Read lines `start`..`end` (at most 2,000) of a file, redacted.

        Raises:
            WorkspaceToolError: Hidden or malformed path, a missing, binary or oversized file, or a link.
        """
        normal = self._readable(path)
        first = max(1, start)
        last = first + READ_MAX_LINES - 1 if end is None else min(max(end, first), first + READ_MAX_LINES - 1)
        # credentials are hidden on the whole file (a key block or a value on the next line spans lines)
        # and only then cut to the slice
        text, truncated = await self._whole(normal)
        lines = policy.split_lines(policy.redact(text))
        content: list[str] = []
        size = 0
        for line in lines[first - 1 : last]:
            size += len(line.encode())
            if size > READ_MAX_BYTES:
                truncated = True
                break
            content.append(line)
        return ReadResult(
            path=normal,
            start=first,
            end=first - 1 + len(content),
            total_lines=len(lines),
            content="".join(content),
            truncated=truncated,
        )

    async def grep(
        self, pattern: str, glob: str | None = None, *, fixed: bool = False, limit: int = GREP_MAX_HITS
    ) -> list[GrepHit]:
        """Search the work tree, never in hidden files; at most 200 hits, redacted.

        Raises:
            WorkspaceToolError: The pattern is empty, over 500 characters or not a regular expression.
        """
        if not 1 <= len(pattern) <= 500 or (glob is not None and len(glob) > 200):
            raise WorkspaceToolError("bad_args", "the pattern is 1..500 characters and the glob at most 200")
        if not fixed and _RUNAWAY.search(pattern):
            raise WorkspaceToolError(
                "bad_args", "repeating a repeated group can run for ages; simplify the pattern"
            )
        listing = await self._call(_TreeOut, "tree", ["--path=", "--depth=20", f"--limit={_LISTING_LIMIT}"])
        # only files that are not hidden are handed to the search, so hidden ones never use up the limit
        paths = [
            entry.path
            for entry in listing.entries
            if entry.type == "file" and not policy.is_hidden(entry.path) and _glob_ok(entry.path, glob)
        ]
        if not paths:
            return []
        args = [f"--pattern={pattern}", f"--limit={_GREP_RAW_HITS}"]
        if fixed:
            args.append("--fixed")
        out = await self._call(_GrepOut, "grep", args, stdin=json.dumps({"paths": paths}))
        allowed = set(paths)
        wanted = re.compile(re.escape(pattern) if fixed else pattern)
        shown: dict[str, list[str]] = {}
        hits: list[GrepHit] = []
        for hit in out.hits:
            if hit.path not in allowed:
                continue
            if hit.path not in shown:
                if len(shown) >= _GREP_MAX_FILES:
                    continue
                shown[hit.path] = await self._redacted_lines(hit.path)
            rows = shown[hit.path]
            # the search runs on what the agent could read, never on a hidden value, so a hit says nothing about one
            if hit.line <= len(rows) and wanted.search(row := rows[hit.line - 1].rstrip("\r\n")):
                hits.append(GrepHit(path=hit.path, line=hit.line, text=row[:_HIT_TEXT_CHARS]))
        return hits[: max(1, min(limit, GREP_MAX_HITS))]

    async def propose(
        self, edits: Sequence[Edit], summary: str = "", *, scope: EditScope = "coder"
    ) -> ProposalResult:
        """Check a complete edit set against base and, if nothing blocks, make it the work tree.

        A proposal always replaces the previous one. A refusal is a normal result (`ok=False` with
        findings) and writes nothing.

        Args:
            edits: The whole edit set.
            summary: What the change does, for the revision record.
            scope: Who proposes. The default, `coder`, may add new test files but not change existing tests or test infrastructure;
                `qa` may only create new test files, in directories that already exist.

        Raises:
            WorkspaceToolError: The sandbox failed to apply an accepted set (the tree is reset).
        """
        normalized, findings = policy.normalize_edits(edits, self._repo, scope)
        paths = sorted({edit.path for edit in normalized})
        keep = self._carried if scope == "coder" else ()
        findings.extend(
            _refusal(
                "carried_file",
                f"{path} is the test QA wrote for this change; it stays as it is and the Coder cannot change it",
                path,
            )
            for path in paths
            if path in keep
        )
        if not findings and scope == "qa":
            findings.extend(await self._missing_directories(paths))
        if not findings and len(paths) > self._repo.max_files_changed:
            findings.append(
                _refusal("too_many_files", f"A change may touch at most {self._repo.max_files_changed} files")
            )
        if findings:
            return ProposalResult(ok=False, findings=findings)
        originals: dict[str, str | None] = {}
        for path in paths:
            try:
                originals[path] = await self._base_text(path)
            except WorkspaceToolError as exc:
                findings.append(_refusal(exc.code, f"{path}: {exc.message}", path))
        if findings:
            return ProposalResult(ok=False, findings=findings)
        state, findings = policy.apply_edits(normalized, originals)
        evaluation = policy.evaluate(state, originals, self._repo, scope)
        findings.extend(evaluation.findings)
        for path, new in state.items():
            if new is not None and new != originals.get(path) and (problem := check_syntax(path, new)):
                message = f"{path} is not valid (line {problem.line}: {problem.message})"
                findings.append(_refusal("syntax_error", message, path))
        if any(finding.level == "block" for finding in findings):
            return ProposalResult(ok=False, findings=findings, files=evaluation.files)
        kept: dict[str, str] = {}
        try:
            kept = await self._read_carried(keep)
        except WorkspaceToolError as exc:
            return ProposalResult(ok=False, findings=[_refusal(exc.code, exc.message)])
        extra = [
            FileChange(path=path, action="create", added=len(policy.split_lines(text)), removed=0)
            for path, text in kept.items()
        ]
        await self._apply(
            {**state, **kept}, {**originals, **dict.fromkeys(kept)}, [*evaluation.files, *extra]
        )
        # the diff shows context lines of the files it touches, so what was hidden in them stays hidden
        hidden = {
            value for text in originals.values() if text is not None for value in policy.hidden_values(text)
        }
        diff = policy.redact(evaluation.diff, hidden)[: policy.MAX_DIFF_CHARS]
        number = None
        if self._revisions is not None:
            number = await self._revisions.record(
                summary=policy.redact(summary)[:SUMMARY_MAX_CHARS],
                files=evaluation.files,
                diff=diff,
                findings=findings,
            )
        return ProposalResult(ok=True, findings=findings, files=evaluation.files, diff=diff, revision=number)

    async def diff(self) -> str:
        """The unified diff base to work, redacted (at most 1 MB)."""
        out = await self._call(_DiffOut, "diff", [])
        # whatever else changed in the tree (a test run rewriting .env) is not for the agent to read
        shown = "".join(chunk for path, chunk in policy.split_diff(out.diff) if not policy.is_hidden(path))
        return policy.redact(shown)[: policy.MAX_DIFF_CHARS]

    async def changed_files(self) -> list[FileChange]:
        """What the work tree differs from base by (hidden paths left out), sorted by path."""
        out = await self._call(_DiffOut, "diff", [])
        return [change for change in out.files if not policy.is_hidden(change.path)]

    async def added_test_files(self) -> list[str]:
        """The new test files in the work tree: created files named like a new test, not test infrastructure."""
        return [
            change.path
            for change in await self.changed_files()
            if change.action == "create"
            and policy.has_test_file_shape(change.path)
            and not policy.is_test_infrastructure(change.path)
        ]

    @contextlib.asynccontextmanager
    async def base_with_files(self, paths: Sequence[str]) -> AsyncIterator[None]:
        """Make the work tree base plus only these changed files, and put the whole change back on exit.

        Used to run the tests a change added against the unchanged code. The tree is restored from a
        snapshot of the change (also when the body raises) and checked to hold the same files as before.

        Raises:
            WorkspaceToolError: A changed file cannot be read, or the tree could not be restored.
        """
        before = await self.changed_files()
        snapshot: dict[str, str | None] = {}
        for change in before:
            if change.action == "delete":
                snapshot[change.path] = None
                continue
            try:
                text, truncated = await self._whole(change.path)
            except WorkspaceToolError as exc:
                raise WorkspaceToolError(
                    "snapshot_failed", f"{change.path} cannot be read ({exc.code})"
                ) from None
            if truncated:
                raise WorkspaceToolError("snapshot_failed", f"{change.path} is too large to set aside")
            snapshot[change.path] = text
        only = {path: snapshot[path] for path in paths}
        if not only:
            raise WorkspaceToolError("snapshot_failed", "no files to keep")
        await self._run("write-set", ["--from-base"], stdin=json.dumps({"files": only}))
        try:
            yield
        finally:
            await self._run("write-set", ["--from-base"], stdin=json.dumps({"files": snapshot}))
            after = await self.changed_files()
            if {(f.path, f.action) for f in after} != {(f.path, f.action) for f in before}:
                raise WorkspaceToolError(
                    "write_mismatch", "the work tree could not be restored to the change"
                )

    async def reset(self, *, keep_carried: bool = False) -> None:
        """Make the work tree a fresh copy of base.

        Args:
            keep_carried: Put the carried test files (see the class doc) back after the reset, so the work tree is
                base plus what QA added.

        Raises:
            WorkspaceToolError: A carried file cannot be read (it is missing from the work tree, or not allowed).
        """
        kept = await self._read_carried(self._carried) if keep_carried else {}
        await self._run("reset", [])
        if kept:
            await self._run("write-set", ["--from-base"], stdin=json.dumps({"files": kept}))

    async def _read_carried(self, paths: Sequence[str]) -> dict[str, str]:
        """The current work-tree text of the carried files, checked to be files QA could have added."""
        out: dict[str, str] = {}
        for raw in paths:
            try:
                path = policy.normalize_path(raw)
            except policy.PathError as exc:
                raise WorkspaceToolError("carried_file", f"{raw!r}: {exc}") from None
            if policy.is_hidden(path) or policy.is_protected(path, self._repo):
                raise WorkspaceToolError("carried_file", f"{path} is not available")
            if not (policy.is_test_path(path) or policy.has_test_file_shape(path)):
                raise WorkspaceToolError("carried_file", f"{path} is not a test file")
            try:
                text, truncated = await self._whole(path)
            except WorkspaceToolError as exc:
                raise WorkspaceToolError(
                    "carried_missing", f"the test {path} is missing from the work tree ({exc.code})"
                ) from None
            if truncated:
                raise WorkspaceToolError("carried_file", f"{path} is too large to carry")
            out[path] = text
        return out

    async def revisions(self) -> list[RevisionRecord]:
        """The accepted proposals of this work item, oldest first (empty without a store)."""
        return [] if self._revisions is None else await self._revisions.list_all()

    async def _apply(
        self, state: dict[str, str | None], originals: dict[str, str | None], expected: list[FileChange]
    ) -> None:
        changed = {path: new for path, new in state.items() if new != originals.get(path)}
        try:
            await self._run("write-set", ["--from-base"], stdin=json.dumps({"files": changed}))
            actual = await self._call(_DiffOut, "diff", [])
        except WorkspaceToolError:
            # a half-written tree must never be left behind
            await self._run("reset", [])
            raise
        # what the tree now differs by must be exactly what was evaluated
        if {(f.path, f.action) for f in actual.files} != {(f.path, f.action) for f in expected}:
            await self._run("reset", [])
            raise WorkspaceToolError(
                "write_mismatch", "the work tree does not match the accepted proposal; it was reset"
            )

    async def _whole(self, path: str, side: str = "work") -> tuple[str, bool]:
        out = await self._call(
            _ReadOut,
            "read",
            [f"--path={path}", f"--side={side}", "--start=1", "--end=0", f"--max-bytes={_WHOLE_FILE_BYTES}"],
        )
        return out.content, out.truncated

    async def _redacted_lines(self, path: str) -> list[str]:
        try:
            text, _ = await self._whole(path)
        except WorkspaceToolError:
            return []
        return policy.split_lines(policy.redact(text))

    async def _missing_directories(self, paths: Sequence[str]) -> list[PolicyFinding]:
        """QA adds files only where the directory already exists in base."""
        findings: list[PolicyFinding] = []
        for path in paths:
            parent = path.rpartition("/")[0]
            if not parent:
                continue
            try:
                out = await self._call(_StatOut, "stat", [f"--path={parent}", "--side=base"])
                exists = out.type == "dir"
            except WorkspaceToolError:
                exists = False
            if not exists:
                findings.append(
                    _refusal(
                        "out_of_scope",
                        f"QA can only add files to existing directories; {parent} is not one",
                        path,
                    )
                )
        return findings

    async def _base_text(self, path: str) -> str | None:
        args = [
            f"--path={path}",
            "--side=base",
            "--start=1",
            "--end=0",
            f"--max-bytes={policy.MAX_FILE_BYTES}",
        ]
        try:
            out = await self._call(_ReadOut, "read", args)
        except WorkspaceToolError as exc:
            if exc.code == "not_found":
                return None
            raise
        if out.truncated:
            raise WorkspaceToolError("too_big", "the file is larger than 300 KB and cannot be edited")
        return out.content

    def _readable(self, path: str, *, allow_root: bool = False) -> str:
        try:
            normal = policy.normalize_path(path, allow_root=allow_root)
        except policy.PathError as exc:
            raise WorkspaceToolError("bad_path", str(exc)) from None
        if policy.is_hidden(normal):
            raise WorkspaceToolError("hidden_path", f"{normal or '.'} is not available")
        return normal

    async def _run(self, tool: str, args: Sequence[str], *, stdin: str | None = None) -> ExecResult:
        result = await self._client.exec_tool(self._id, tool, args, stdin=stdin)
        if result.exit_code != 0:
            try:
                error = _CliError.model_validate_json(result.stderr)
            except ValidationError:
                raise WorkspaceToolError("tool_failed", f"{tool} failed") from None
            raise WorkspaceToolError(error.code, policy.redact(error.message)[:_MESSAGE_CHARS])
        return result

    async def _call[T: BaseModel](
        self, model: type[T], tool: str, args: Sequence[str], *, stdin: str | None = None
    ) -> T:
        result = await self._run(tool, args, stdin=stdin)
        try:
            return model.model_validate_json(result.stdout)
        except ValidationError:
            raise WorkspaceToolError("bad_output", f"{tool} answered with something unexpected") from None


def _glob_ok(path: str, glob: str | None) -> bool:
    return (
        glob is None or fnmatch.fnmatchcase(path, glob) or fnmatch.fnmatchcase(path.rsplit("/", 1)[-1], glob)
    )


def _refusal(code: str, message: str, path: str = "") -> PolicyFinding:
    return PolicyFinding(level="block", code=code, message=message, path=path)
