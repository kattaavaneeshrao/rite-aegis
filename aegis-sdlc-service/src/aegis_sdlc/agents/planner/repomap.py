# Repository map: the idea and ranking scheme follow aider/repomap.py from Aider
# (https://github.com/Aider-AI/aider, Copyright Aider AI contributors, Apache License 2.0).
# This is a re-implementation for Aegis's workspace tools, not a copy of Aider's code. Changes from Aider:
# definitions come from line patterns instead of tree-sitter tag queries, files are read through
# `WorkspaceTools` (redacted, path-checked, capped), hints come from the incident and diagnosis, and there is
# no cache. Files are ranked with personalised PageRank over a "file mentions a name another file defines"
# graph and the result is cut to a token budget. See THIRD_PARTY_NOTICES.d/plan-qa.md.
"""A compact map of the repository for a prompt: the most relevant files with their definitions."""

from __future__ import annotations

import asyncio
import re
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from aegis_sdlc.workspace import policy
from aegis_sdlc.workspace.tools import WorkspaceToolError, WorkspaceTools

MAX_CANDIDATES = 60
READ_LINES = 600
_LINE_CHARS = 200
_CHARS_PER_TOKEN = 4
_PARALLEL = 8
_PAGERANK_ITERATIONS = 30
_DAMPING = 0.85
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]{3,}")
_MODS = r"(?:(?:public|protected|private|static|final|abstract|synchronized|export|default|async)[ \t]+)*"
_DEFS: dict[str, re.Pattern[str]] = {
    "python": re.compile(r"^[ \t]*(?:async[ \t]+)?(?:def|class)[ \t]+([A-Za-z_]\w*)"),
    "java": re.compile(
        rf"^[ \t]*{_MODS}(?:class|interface|enum|record)[ \t]+([A-Za-z_]\w*)"
        rf"|^[ \t]*{_MODS}[\w<>\[\], ?.]+[ \t]+([A-Za-z_]\w*)[ \t]*\([^;]*$"
    ),
    "js": re.compile(
        rf"^[ \t]*{_MODS}(?:function\*?|class|interface|type|enum)[ \t]+([A-Za-z_$][\w$]*)"
        rf"|^[ \t]*{_MODS}(?:const|let|var)[ \t]+([A-Za-z_$][\w$]*)[ \t]*=[ \t]*(?:async[ \t]*)?(?:\(|function|[\w$]+[ \t]*=>)"
    ),
    "go": re.compile(r"^func[ \t]+(?:\([^)]*\)[ \t]*)?([A-Za-z_]\w*)|^type[ \t]+([A-Za-z_]\w*)"),
}
_STOP = frozenset(
    {"self", "this", "true", "false", "none", "null", "return", "class", "def", "from", "import"}
)


@dataclass(frozen=True)
class RepoMap:
    """The rendered map and what went into it."""

    text: str
    files_ranked: int
    files_shown: int


@dataclass
class _File:
    path: str
    defs: list[tuple[int, str, str]]  # (line, name, line text)
    mentions: set[str]


def hints_from(texts: Iterable[str], extra_paths: Sequence[str] = ()) -> tuple[set[str], set[str]]:
    """Paths and identifiers an incident or diagnosis names: `(path_hints, name_hints)`."""
    paths: set[str] = set(extra_paths)
    names: set[str] = set()
    for text in texts:
        for token in re.findall(r"[\w./\\-]+\.(?:py|java|js|jsx|ts|tsx|mjs|go)\b", text[:50_000]):
            paths.add(token.replace("\\", "/").lstrip("./"))
        for ident in _IDENT.findall(text[:20_000]):
            if ident.lower() not in _STOP:
                names.add(ident)
    return paths, names


def _path_score(path: str, path_hints: set[str], name_hints: set[str]) -> float:
    score = 0.0
    if any(path == h or path.endswith(f"/{h}") or h.endswith(f"/{path}") for h in path_hints):
        score += 10.0
    parts = {p.lower() for p in re.split(r"[/._-]", path) if len(p) > 3}
    score += 1.0 * len(parts & {n.lower() for n in name_hints})
    if policy.is_test_path(path):
        score -= 0.5
    return score - 0.01 * path.count("/")


async def build_repo_map(
    tools: WorkspaceTools,
    *,
    path_hints: set[str],
    name_hints: set[str],
    token_budget: int,
) -> RepoMap:
    """Rank the source files by relevance to the hints and render definitions up to `token_budget` tokens.

    Raises:
        WorkspaceToolError: The listing itself failed (a per-file read failure only drops that file).
    """
    entries = await tools.tree("", depth=20)
    sources = [e.path for e in entries if e.type == "file" and policy.language_of(e.path) is not None]
    if not sources:
        return RepoMap("(no source files found)", 0, 0)
    ordered = sorted(sources, key=lambda p: (-_path_score(p, path_hints, name_hints), p))[:MAX_CANDIDATES]
    gate = asyncio.Semaphore(_PARALLEL)

    async def load(path: str) -> _File | None:
        async with gate:
            return await _scan(tools, path)

    scanned = [f for f in await asyncio.gather(*(load(p) for p in ordered)) if f is not None]
    ranks = _rank(scanned, path_hints, name_hints)
    parts: list[str] = []
    budget = token_budget * _CHARS_PER_TOKEN
    shown = 0
    for file in sorted(scanned, key=lambda f: (-ranks[f.path], f.path)):
        block = [f"{file.path}:"]
        block += [f"  {line}: {text}" for line, _name, text in file.defs[:25]]
        rendered = "\n".join(block) + "\n"
        if len(rendered) > budget and shown:
            break
        parts.append(rendered)
        budget -= len(rendered)
        shown += 1
    return RepoMap("".join(parts).rstrip() or "(empty)", len(scanned), shown)


async def _scan(tools: WorkspaceTools, path: str) -> _File | None:
    pattern = _DEFS.get(policy.language_of(path) or "")
    if pattern is None:
        return None
    try:
        chunk = await tools.read(path, 1, READ_LINES)
    except WorkspaceToolError:
        return None
    defs: list[tuple[int, str, str]] = []
    mentions: set[str] = set()
    for number, raw in enumerate(chunk.content.splitlines(), start=chunk.start):
        line = raw[:_LINE_CHARS]
        found = pattern.match(line)
        if found:
            name = next((g for g in found.groups() if g), "")
            if name and name.lower() not in _STOP:
                defs.append((number, name, line.strip()))
        mentions.update(m for m in _IDENT.findall(line) if m.lower() not in _STOP)
    return _File(path, defs, mentions)


def _rank(files: list[_File], path_hints: set[str], name_hints: set[str]) -> dict[str, float]:
    """Personalised PageRank: a file points at the files that define names it mentions."""
    definers: dict[str, list[str]] = defaultdict(list)
    for file in files:
        for _line, name, _text in file.defs:
            definers[name].append(file.path)
    edges: dict[str, dict[str, float]] = {f.path: defaultdict(float) for f in files}
    for file in files:
        for name in file.mentions:
            targets = [t for t in definers.get(name, ()) if t != file.path]
            for target in targets:
                weight = 2.0 if name in name_hints else 1.0
                edges[file.path][target] += weight / len(targets)
    personal = {f.path: 1.0 + max(0.0, _path_score(f.path, path_hints, name_hints)) for f in files}
    total = sum(personal.values())
    personal = {p: v / total for p, v in personal.items()}
    rank = dict(personal)
    for _ in range(_PAGERANK_ITERATIONS):
        nxt = {p: (1 - _DAMPING) * personal[p] for p in rank}
        for source, out in edges.items():
            out_total = sum(out.values())
            if out_total == 0:
                for p in nxt:
                    nxt[p] += _DAMPING * rank[source] * personal[p]
                continue
            for target, weight in out.items():
                nxt[target] += _DAMPING * rank[source] * weight / out_total
        rank = nxt
    # a file that defines a hinted name is what the diagnosis is about
    for file in files:
        if any(name in name_hints for _l, name, _t in file.defs):
            rank[file.path] *= 2.0
    return rank
