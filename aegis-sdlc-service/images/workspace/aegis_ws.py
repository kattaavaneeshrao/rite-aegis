#!/usr/bin/env python3
"""aegis-ws: the tool CLI that sandboxd runs inside the workspace container.

Standard library only, so the workspace image needs nothing beyond Python. `run` is a pure
function over argv, stdin and a root directory, so the test fake can call it in-process; `main` is
the entry point (root `/ws`, with `base/` and `work/` inside).

This is a dumb file tool and holds no policy (hidden files, protected paths and test rules are the
worker's). It does treat its input as hostile: it never follows a symlink, refuses any path that
could leave its side of the tree, and replaces files only by renaming a finished temporary file.

Errors exit 1 with `{"code": ..., "message": ...}` on stderr; success prints one JSON object.
"""

from __future__ import annotations

import argparse
import difflib
import fnmatch
import json
import os
import re
import secrets
import shutil
import stat
import sys
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import NoReturn

VERSION = "2"
ROOT = Path("/ws")

type ToolResult = tuple[int, str, str]
"""`(exit_code, stdout, stderr)`."""

MAX_READ_FILE = 2 * 1024 * 1024
MAX_GREP_FILE = 1024 * 1024
MAX_PATH_CHARS = 400
MAX_WRITE_FILES = 100
MAX_DIFF_CHARS = 1024 * 1024
TREE_LIMIT_MAX = 20_000
GREP_LIMIT_MAX = 1000
HIT_TEXT_CHARS = 300
_PATTERN_MAX = 500
# listings and searches skip these; `.git` is also kept out of diffs and writes
_SKIP_DIRS = frozenset({".git", "node_modules", "__pycache__", ".pytest_cache", ".venv", "venv"})
_STAGE_PREFIX = ".aegis-stage-"


class ToolError(Exception):
    """A request the tool refuses; `code` is stable, `message` is safe to show."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise ToolError("bad_args", message)


def _parser(name: str) -> _Parser:
    return _Parser(prog=f"aegis-ws {name}", add_help=False, allow_abbrev=False)


def _side_option(parser: _Parser) -> None:
    parser.add_argument("--side", choices=("base", "work"), default="work")


def _dump(value: object) -> ToolResult:
    return 0, json.dumps(value, ensure_ascii=True, separators=(",", ":")) + "\n", ""


# --- paths -----------------------------------------------------------------------------------


def _split(rel: str, *, allow_empty: bool = False) -> list[str]:
    """The components of a relative path, or ToolError if it could leave its side of the tree."""
    if len(rel) > MAX_PATH_CHARS or "\x00" in rel or "\\" in rel or rel.startswith("/"):
        raise ToolError("bad_path", "paths are relative, forward-slashed and at most 400 characters")
    parts = [part for part in rel.split("/") if part not in ("", ".")]
    if ".." in parts:
        raise ToolError("bad_path", "a path may not contain '..'")
    if not parts and not allow_empty:
        raise ToolError("bad_path", "a path is required")
    return parts


def _side_root(root: Path, side: str) -> Path:
    path = root / side
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        raise ToolError("not_found", f"the {side} tree does not exist") from None
    if not stat.S_ISDIR(mode):
        raise ToolError("symlink", f"the {side} tree is not a plain directory")
    return path


def _lstat(path: Path) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None


def _resolve(base: Path, parts: Sequence[str]) -> tuple[Path, os.stat_result | None]:
    """Walk `parts` from `base` without following links.

    Returns:
        The path and its lstat result (None if the last component does not exist).

    Raises:
        ToolError: A component above the last is missing, is a symlink or is not a directory, or
            the last one is a symlink.
    """
    current = base
    result: os.stat_result | None = os.lstat(base)
    for index, part in enumerate(parts):
        current = current / part
        result = _lstat(current)
        last = index == len(parts) - 1
        if result is None:
            if last:
                return current, None
            raise ToolError("not_found", "no such path")
        if stat.S_ISLNK(result.st_mode):
            raise ToolError("symlink", "symbolic links are not followed")
        if not last and not stat.S_ISDIR(result.st_mode):
            raise ToolError("not_found", "no such path")
    return current, result


def _relative(base: Path, path: Path) -> str:
    return path.relative_to(base).as_posix()


def _read_regular(path: Path, limit: int) -> bytes:
    """Read a regular file opened with O_NOFOLLOW, so a swap after the checks cannot redirect it."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        raise ToolError("symlink", "the file cannot be opened without following a link") from None
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ToolError("not_file", "not a regular file")
        if info.st_nlink > 1:
            raise ToolError("not_file", "files with several hard links are not read")
        if info.st_size > limit:
            raise ToolError("too_big", f"the file is larger than {limit} bytes")
        return handle.read(limit + 1)


def _decode(data: bytes) -> str:
    if b"\x00" in data[:8192]:
        raise ToolError("not_text", "the file is binary")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise ToolError("not_text", "the file is not valid UTF-8") from None


def _lines(text: str) -> list[str]:
    """Split on `\\n` only (`str.splitlines` also splits on form feeds and Unicode separators)."""
    parts = text.split("\n")
    lines = [part + "\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def _walk_files(base: Path, start: Path) -> Iterator[Path]:
    """Regular files under `start` in sorted order, skipping links and the skipped directories."""
    try:
        entries = sorted(os.scandir(start), key=lambda entry: entry.name)
    except OSError:
        return
    for entry in entries:
        if entry.is_symlink():
            continue
        if entry.is_dir(follow_symlinks=False):
            if entry.name not in _SKIP_DIRS:
                yield from _walk_files(base, Path(entry.path))
        elif entry.is_file(follow_symlinks=False):
            yield Path(entry.path)


# --- read-only tools -------------------------------------------------------------------------


def _tree(args: Sequence[str], stdin: str, root: Path) -> ToolResult:
    parser = _parser("tree")
    parser.add_argument("--path", default="")
    parser.add_argument("--depth", type=int, default=2)
    parser.add_argument("--limit", type=int, default=2000)
    _side_option(parser)
    options = parser.parse_args(args)
    if not 1 <= options.depth <= 20 or not 1 <= options.limit <= TREE_LIMIT_MAX:
        raise ToolError("bad_args", "depth is 1..20 and limit is 1..20000")
    base = _side_root(root, options.side)
    start, info = _resolve(base, _split(options.path, allow_empty=True))
    if info is None or not stat.S_ISDIR(info.st_mode):
        raise ToolError("not_found", "no such directory")
    entries: list[dict[str, object]] = []
    truncated = False

    def visit(directory: Path, depth: int) -> None:
        nonlocal truncated
        for entry in sorted(os.scandir(directory), key=lambda item: item.name):
            if truncated:
                return
            if entry.is_symlink() or entry.name in _SKIP_DIRS:
                continue
            is_dir = entry.is_dir(follow_symlinks=False)
            if not is_dir and not entry.is_file(follow_symlinks=False):
                continue
            if len(entries) >= options.limit:
                truncated = True
                return
            kind = "dir" if is_dir else "file"
            size = 0 if is_dir else entry.stat(follow_symlinks=False).st_size
            entries.append({"path": _relative(base, Path(entry.path)), "type": kind, "size": size})
            if is_dir and depth < options.depth:
                visit(Path(entry.path), depth + 1)

    visit(start, 1)
    return _dump({"entries": entries, "truncated": truncated})


def _read(args: Sequence[str], stdin: str, root: Path) -> ToolResult:
    parser = _parser("read")
    parser.add_argument("--path", required=True)
    parser.add_argument("--start", type=int, default=1)
    parser.add_argument("--end", type=int, default=0, help="last line; 0 means to the end")
    parser.add_argument("--max-bytes", type=int, default=300_000)
    _side_option(parser)
    options = parser.parse_args(args)
    if options.start < 1 or options.end < 0 or options.max_bytes < 1:
        raise ToolError("bad_args", "start is at least 1; end and max-bytes are positive")
    base = _side_root(root, options.side)
    path, info = _resolve(base, _split(options.path))
    if info is None:
        raise ToolError("not_found", "no such file")
    if stat.S_ISDIR(info.st_mode):
        raise ToolError("is_dir", "that path is a directory")
    lines = _lines(_decode(_read_regular(path, MAX_READ_FILE)))
    last = len(lines) if options.end == 0 else min(options.end, len(lines))
    selected: list[str] = []
    size = 0
    truncated = False
    for line in lines[options.start - 1 : last]:
        size += len(line.encode())
        if size > options.max_bytes:
            truncated = True
            break
        selected.append(line)
    end = options.start - 1 + len(selected)
    return _dump(
        {
            "path": _relative(base, path),
            "start": options.start,
            "end": end,
            "total_lines": len(lines),
            "content": "".join(selected),
            "truncated": truncated or end < last,
        }
    )


def _grep(args: Sequence[str], stdin: str, root: Path) -> ToolResult:
    parser = _parser("grep")
    parser.add_argument("--pattern", required=True)
    parser.add_argument("--glob", default="")
    parser.add_argument("--fixed", action="store_true")
    parser.add_argument("--ignore-case", action="store_true")
    parser.add_argument("--limit", type=int, default=100)
    _side_option(parser)
    options = parser.parse_args(args)
    if not 1 <= options.limit <= GREP_LIMIT_MAX or not 1 <= len(options.pattern) <= _PATTERN_MAX:
        raise ToolError("bad_args", "limit is 1..1000 and the pattern 1..500 characters")
    source = re.escape(options.pattern) if options.fixed else options.pattern
    try:
        regex = re.compile(source, re.IGNORECASE if options.ignore_case else 0)
    except re.error as exc:
        raise ToolError("bad_args", f"invalid pattern: {exc}") from None
    base = _side_root(root, options.side)
    allowed = _allowed_paths(stdin)
    hits: list[dict[str, object]] = []
    truncated = False
    for path in _grep_candidates(base, allowed):
        relative = _relative(base, path)
        name = path.name
        if options.glob and not (
            fnmatch.fnmatchcase(relative, options.glob) or fnmatch.fnmatchcase(name, options.glob)
        ):
            continue
        text = _grep_text(path)
        if text is None:
            continue
        for number, line in enumerate(_lines(text), 1):
            if regex.search(line):
                if len(hits) >= options.limit:
                    truncated = True
                    break
                hits.append({"path": relative, "line": number, "text": line.rstrip("\r\n")[:HIT_TEXT_CHARS]})
        if truncated:
            break
    return _dump({"hits": hits, "truncated": truncated})


def _allowed_paths(stdin: str) -> list[str] | None:
    """The optional `{"paths": [...]}` on stdin that restricts a search to those files."""
    if not stdin.strip():
        return None
    try:
        data = json.loads(stdin)
    except ValueError:
        raise ToolError("bad_args", "stdin is not JSON") from None
    paths = data.get("paths") if isinstance(data, dict) else None
    if not isinstance(paths, list) or not all(isinstance(item, str) for item in paths):
        raise ToolError("bad_args", 'stdin must be {"paths": [string, ...]}')
    return paths


def _grep_candidates(base: Path, allowed: list[str] | None) -> Iterator[Path]:
    if allowed is None:
        yield from _walk_files(base, base)
        return
    for relative in sorted(set(allowed)):
        try:
            path, info = _resolve(base, _split(relative))
        except ToolError:
            continue
        if info is not None and stat.S_ISREG(info.st_mode):
            yield path


def _grep_text(path: Path) -> str | None:
    try:
        return _decode(_read_regular(path, MAX_GREP_FILE))
    except ToolError:
        return None


def _stat(args: Sequence[str], stdin: str, root: Path) -> ToolResult:
    parser = _parser("stat")
    parser.add_argument("--path", required=True)
    _side_option(parser)
    options = parser.parse_args(args)
    base = _side_root(root, options.side)
    path, info = _resolve_for_stat(base, _split(options.path))
    if info is None:
        return _dump({"path": options.path, "type": "missing", "size": 0})
    mode = info.st_mode
    kind = (
        "symlink"
        if stat.S_ISLNK(mode)
        else "dir"
        if stat.S_ISDIR(mode)
        else "file"
        if stat.S_ISREG(mode)
        else "other"
    )
    return _dump({"path": _relative(base, path), "type": kind, "size": info.st_size if kind == "file" else 0})


def _resolve_for_stat(base: Path, parts: Sequence[str]) -> tuple[Path, os.stat_result | None]:
    """Like `_resolve`, but a link in the last place is reported instead of refused."""
    parent, info = _resolve(base, parts[:-1])
    if info is None or (parts[:-1] and not stat.S_ISDIR(info.st_mode)):
        raise ToolError("not_found", "no such path")
    final = parent / parts[-1]
    return final, _lstat(final)


# --- diff ------------------------------------------------------------------------------------


def _text_or_none(path: Path) -> str | None:
    try:
        return _decode(_read_regular(path, MAX_READ_FILE))
    except ToolError:
        return None


def _file_map(base: Path) -> dict[str, Path]:
    found: dict[str, Path] = {}
    for path in _tracked_files(base, base):
        found[_relative(base, path)] = path
    return found


def _tracked_files(base: Path, start: Path) -> Iterator[Path]:
    """Every regular file except links and `.git`; diff sees `node_modules` and the rest."""
    try:
        entries = sorted(os.scandir(start), key=lambda entry: entry.name)
    except OSError:
        return
    for entry in entries:
        if entry.is_symlink():
            continue
        if entry.is_dir(follow_symlinks=False):
            if entry.name != ".git":
                yield from _tracked_files(base, Path(entry.path))
        elif entry.is_file(follow_symlinks=False):
            yield Path(entry.path)


def _diff(args: Sequence[str], stdin: str, root: Path) -> ToolResult:
    base_tree, work_tree = _side_root(root, "base"), _side_root(root, "work")
    before, after = _file_map(base_tree), _file_map(work_tree)
    files: list[dict[str, object]] = []
    chunks: list[str] = []
    size = 0
    truncated = False
    for relative in sorted(before.keys() | after.keys()):
        old_path, new_path = before.get(relative), after.get(relative)
        if old_path is not None and new_path is not None and _same_bytes(old_path, new_path):
            continue
        old = _text_or_none(old_path) if old_path is not None else ""
        new = _text_or_none(new_path) if new_path is not None else ""
        action = "create" if old_path is None else "delete" if new_path is None else "modify"
        if old is None or new is None:
            files.append({"path": relative, "action": action, "added": 0, "removed": 0})
            chunks.append(f"Binary files a/{relative} and b/{relative} differ\n")
            continue
        old_lines, new_lines = _lines(old), _lines(new)
        delta = list(
            difflib.unified_diff(
                old_lines,
                new_lines,
                "/dev/null" if old_path is None else f"a/{relative}",
                "/dev/null" if new_path is None else f"b/{relative}",
                n=3,
            )
        )
        added = sum(1 for row in delta if row.startswith("+") and not row.startswith("+++"))
        removed = sum(1 for row in delta if row.startswith("-") and not row.startswith("---"))
        files.append({"path": relative, "action": action, "added": added, "removed": removed})
        chunk = "".join(
            row if row.endswith("\n") else row + "\n\\ No newline at end of file\n" for row in delta
        )
        size += len(chunk)
        if size > MAX_DIFF_CHARS:
            truncated = True
            continue
        chunks.append(chunk)
    return _dump({"files": files, "diff": "".join(chunks), "truncated": truncated})


def _same_bytes(first: Path, second: Path) -> bool:
    try:
        return first.stat().st_size == second.stat().st_size and first.read_bytes() == second.read_bytes()
    except OSError:
        return False


# --- changing the work tree ------------------------------------------------------------------


def _write_set(args: Sequence[str], stdin: str, root: Path) -> ToolResult:
    parser = _parser("write-set")
    parser.add_argument("--from-base", action="store_true", help="start from a fresh copy of base")
    options = parser.parse_args(args)
    try:
        data = json.loads(stdin)
    except ValueError:
        raise ToolError("bad_args", "stdin is not JSON") from None
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, dict) or not 0 < len(files) <= MAX_WRITE_FILES:
        raise ToolError("bad_args", 'stdin must be {"files": {path: text | null}} with 1..100 files')
    work = _side_root(root, "work")
    # with --from-base the set is checked against base, which is what work becomes before it is applied
    checked = _side_root(root, "base") if options.from_base else work
    plan: list[tuple[Path, str | None, list[str]]] = []
    seen: set[Path] = set()
    for relative, content in files.items():
        if not isinstance(relative, str) or not (content is None or isinstance(content, str)):
            raise ToolError("bad_args", "paths are strings and contents are text or null")
        parts = _split(relative)
        if any(part.lower() == ".git" for part in parts):
            raise ToolError("bad_path", "that path cannot be changed")
        if isinstance(content, str) and "\x00" in content:
            raise ToolError("not_text", "content cannot contain NUL")
        target = _checked_target(checked, parts, delete=content is None)
        if target in seen:
            raise ToolError("bad_path", "a path appears twice")
        seen.add(target)
        plan.append((work.joinpath(*parts), content, parts))
    # a path that is a file in one entry and a directory in another cannot both be written
    prefixes = {tuple(parts) for _, _, parts in plan}
    for _, _, parts in plan:
        if any(tuple(parts[:size]) in prefixes for size in range(1, len(parts))):
            raise ToolError("bad_path", "a path is both a file and a directory of another path in the set")
    # staged beside the trees (same volume, so renames are atomic); every file is written before the first rename
    staging = root / f"{_STAGE_PREFIX}{secrets.token_hex(8)}"
    staging.mkdir(mode=0o700)
    try:
        staged = [
            _stage(staging, index, work.joinpath(*parts), content)
            for index, (_, content, parts) in enumerate(plan)
        ]
        if options.from_base:
            _reset(["--internal"], "", root)
            work = _side_root(root, "work")
        written: list[str] = []
        deleted: list[str] = []
        try:
            for (_, content, parts), source in zip(plan, staged, strict=True):
                target = work.joinpath(*parts)
                if content is None:
                    target.unlink()
                    _prune(work, target.parent)
                    deleted.append("/".join(parts))
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    _ensure_plain_parents(work, parts)
                    source.replace(target)
                    written.append("/".join(parts))
        except (OSError, ToolError):
            # all or nothing: a failure part-way leaves the tree as base, never half a change
            if options.from_base:
                _reset(["--internal"], "", root)
            raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return _dump({"written": written, "deleted": deleted})


def _checked_target(work: Path, parts: Sequence[str], *, delete: bool) -> Path:
    """Validate the parents (existing ones must be real directories) and the target before anything is written."""
    current = work
    for part in parts[:-1]:
        current = current / part
        info = _lstat(current)
        if info is None:
            continue
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise ToolError("symlink", "a parent of that path is a link or not a directory")
    target = current / parts[-1]
    info = _lstat(target)
    if info is not None and not stat.S_ISREG(info.st_mode):
        raise ToolError(
            "symlink" if stat.S_ISLNK(info.st_mode) else "not_file", "the target is not a plain file"
        )
    if delete and info is None:
        raise ToolError("not_found", "cannot delete a file that does not exist")
    return target


def _ensure_plain_parents(work: Path, parts: Sequence[str]) -> None:
    current = work
    for part in parts[:-1]:
        current = current / part
        if not stat.S_ISDIR(os.lstat(current).st_mode):
            raise ToolError("symlink", "a parent of that path is a link")


def _stage(staging: Path, index: int, target: Path, content: str | None) -> Path:
    path = staging / str(index)
    if content is None:
        return path
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(content.encode("utf-8"))
        handle.flush()
        os.fsync(handle.fileno())
    existing = _lstat(target)
    path.chmod((existing.st_mode & 0o777) if existing is not None else 0o644)
    return path


def _prune(work: Path, directory: Path) -> None:
    """Remove directories a deletion left empty, never `work` itself."""
    while directory != work:
        try:
            directory.rmdir()
        except OSError:
            return
        directory = directory.parent


def _reset(args: Sequence[str], stdin: str, root: Path) -> ToolResult:
    if args not in ([], ["--internal"]):
        raise ToolError("bad_args", "reset takes no arguments")
    base = _side_root(root, "base")
    fresh, stale = root / "work.new", root / "work.old"
    for leftover in (fresh, stale):
        shutil.rmtree(leftover, ignore_errors=True)
    # symlinks=True copies links as links; nothing here ever reads through one
    shutil.copytree(base, fresh, symlinks=True)
    work = root / "work"
    if os.path.lexists(work):
        work.rename(stale)
    fresh.rename(work)
    shutil.rmtree(stale, ignore_errors=True)
    return _dump({"reset": True})


# --- entry points ----------------------------------------------------------------------------


def _ping(args: Sequence[str], stdin: str, root: Path) -> ToolResult:
    return 0, "pong\n", ""


def _version(args: Sequence[str], stdin: str, root: Path) -> ToolResult:
    return 0, f"aegis-ws {VERSION}\n", ""


COMMANDS: dict[str, Callable[[Sequence[str], str, Path], ToolResult]] = {
    "ping": _ping,
    "version": _version,
    "tree": _tree,
    "read": _read,
    "grep": _grep,
    "stat": _stat,
    "diff": _diff,
    "write-set": _write_set,
    "reset": _reset,
}


def run(argv: Sequence[str], stdin: str, root: Path = ROOT) -> ToolResult:
    """Run one subcommand.

    Args:
        argv: The subcommand followed by its arguments.
        stdin: Text for the subcommand's standard input.
        root: The directory holding `base/` and `work/` (`/ws` in the container).

    Returns:
        Exit code, standard output and standard error. An unknown subcommand exits 2; a refused
        request exits 1 with a JSON error on stderr.
    """
    if not argv or argv[0] not in COMMANDS:
        return 2, "", f"usage: aegis-ws {{{'|'.join(sorted(COMMANDS))}}} [args...]\n"
    try:
        return COMMANDS[argv[0]](argv[1:], stdin, root)
    except ToolError as exc:
        return 1, "", json.dumps({"code": exc.code, "message": exc.message}) + "\n"
    except OSError as exc:
        return 1, "", json.dumps({"code": "io_error", "message": exc.strerror or "I/O error"}) + "\n"


def main() -> int:
    """Read stdin only when it is piped, run the subcommand and print its streams."""
    stdin = "" if sys.stdin.isatty() else sys.stdin.read()
    # the variable is for tests that run the script on a temporary tree; the container never sets it
    code, out, err = run(sys.argv[1:], stdin, Path(os.environ.get("AEGIS_WS_ROOT", str(ROOT))))
    sys.stdout.write(out)
    sys.stderr.write(err)
    return code


if __name__ == "__main__":
    sys.exit(main())
