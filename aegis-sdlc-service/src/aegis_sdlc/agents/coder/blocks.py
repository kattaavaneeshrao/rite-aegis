# Licensed under the Apache License, Version 2.0 (the "License"); you may not use this file except in
# compliance with the License. You may obtain a copy of the License at
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Derived from aider/coders/editblock_coder.py and aider/coders/editblock_prompts.py in Aider
# (https://github.com/Aider-AI/aider), Copyright Aider-AI contributors, Apache License 2.0.
#
# CHANGES (Aegis, November 2026): the parser and the tolerant matcher were rewritten as pure functions
# with no file or model access. `locate` returns the exact span that matched instead of rewriting the
# file, so the caller can hand the policy an exact `old` text; a span that matches more than once is
# refused instead of the first one being taken; the "..." elision and the edit-distance fallback were
# not ported. See services/sdlc/THIRD_PARTY_NOTICES.d/coder.md.
"""SEARCH/REPLACE blocks: parse a model reply and find where each block applies, tolerating whitespace."""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass

_HEAD = re.compile(r"^<{5,9} SEARCH>?\s*$")
_DIVIDER = re.compile(r"^={5,9}\s*$")
_UPDATED = re.compile(r"^>{5,9} REPLACE\s*$")
_FENCE = re.compile(r"^\s*(`{3,}|~{3,})\w*\s*$")
_SIMILAR_THRESHOLD = 0.6
_LOOK_BACK = 3


class EditBlockError(ValueError):
    """A reply whose blocks cannot be read, or a block that does not apply. The message is for the model."""


@dataclass(frozen=True)
class Block:
    """One SEARCH/REPLACE block."""

    path: str
    search: str
    replace: str


@dataclass(frozen=True)
class Located:
    """Where a block applies: lines `start` to `end` (exclusive, 0-based) and the replacement re-indented to fit."""

    start: int
    end: int
    old: str
    new: str


def _filename(line: str) -> str | None:
    if _FENCE.match(line) or not line.strip():
        return None
    name = line.strip().strip("`*#:").strip().strip("'\"")
    if not name or name[0] in "<=>":
        return None
    return name


def parse_blocks(reply: str) -> list[Block]:
    """Read every SEARCH/REPLACE block in `reply`.

    The file name is the nearest line above a block's SEARCH line (fences and decoration removed); a
    block without one reuses the previous block's file.

    Raises:
        EditBlockError: A block is cut short, has no file name, or the reply holds no block at all.
    """
    lines = reply.replace("\r\n", "\n").split("\n")
    blocks: list[Block] = []
    current: str | None = None
    index = 0
    while index < len(lines):
        if not _HEAD.match(lines[index].strip()):
            index += 1
            continue
        for back in range(index - 1, max(index - 1 - _LOOK_BACK, -1), -1):
            # the previous block's closing line ends the search: lines above it are its replacement text, not a name
            if _UPDATED.match(lines[back].strip()):
                break
            if name := _filename(lines[back]):
                current = name
                break
        if current is None:
            raise EditBlockError("a SEARCH/REPLACE block has no file path on the line before it")
        index += 1
        search: list[str] = []
        while index < len(lines) and not _DIVIDER.match(lines[index].strip()):
            if _UPDATED.match(lines[index].strip()) or _HEAD.match(lines[index].strip()):
                raise EditBlockError(
                    f"{current}: expected a ======= line between the SEARCH and REPLACE parts"
                )
            search.append(lines[index])
            index += 1
        if index >= len(lines):
            raise EditBlockError(f"{current}: the block ends before its ======= line")
        index += 1
        replace: list[str] = []
        while index < len(lines) and not _UPDATED.match(lines[index].strip()):
            if _DIVIDER.match(lines[index].strip()) or _HEAD.match(lines[index].strip()):
                raise EditBlockError(f"{current}: expected a >>>>>>> REPLACE line to close the block")
            replace.append(lines[index])
            index += 1
        if index >= len(lines):
            raise EditBlockError(f"{current}: the block ends before its >>>>>>> REPLACE line")
        index += 1
        blocks.append(Block(current, "".join(f"{x}\n" for x in search), "".join(f"{x}\n" for x in replace)))
    if not blocks:
        raise EditBlockError("the reply holds no SEARCH/REPLACE block")
    return blocks


def _keepends(text: str) -> list[str]:
    return text.splitlines(keepends=True)


def _exact(whole: list[str], part: list[str]) -> list[int]:
    size = len(part)
    return [i for i in range(len(whole) - size + 1) if whole[i : i + size] == part]


def _trailing_tolerant(whole: list[str], part: list[str]) -> list[int]:
    want = [x.rstrip() for x in part]
    size = len(part)
    return [i for i in range(len(whole) - size + 1) if [x.rstrip() for x in whole[i : i + size]] == want]


def _indent_tolerant(whole: list[str], part: list[str]) -> list[tuple[int, str]]:
    """Windows that match `part` once one uniform indentation is added to every non-blank line of it."""
    size = len(part)
    wanted = [x.strip() for x in part]
    hits: list[tuple[int, str]] = []
    if not any(wanted):
        return hits
    for i in range(len(whole) - size + 1):
        prefix: str | None = None
        ok = True
        for have, want, raw in zip(whole[i : i + size], wanted, part, strict=True):
            if not want:
                if have.strip():
                    ok = False
                    break
                continue
            if have.strip() != want:
                ok = False
                break
            have_indent = have[: len(have) - len(have.lstrip())]
            want_indent = raw[: len(raw) - len(raw.lstrip())]
            if not have_indent.endswith(want_indent):
                ok = False
                break
            shift = have_indent[: len(have_indent) - len(want_indent)]
            if prefix is not None and prefix != shift:
                ok = False
                break
            prefix = shift
        if ok and prefix:
            hits.append((i, prefix))
    return hits


def _strip_blank_edges(lines: list[str]) -> list[str]:
    start, end = 0, len(lines)
    while start < end and not lines[start].strip():
        start += 1
    while end > start and not lines[end - 1].strip():
        end -= 1
    return lines[start:end]


def locate(text: str, search: str, replace: str) -> Located:
    """Find the one place `search` applies in `text` and return it with the replacement adjusted.

    Tried in order, the first strategy that finds anything decides: exact lines; ignoring trailing
    whitespace; ignoring blank lines at the edges of the block; a uniform indentation that the block
    lacks (the replacement gets the same indentation).

    Raises:
        EditBlockError: Nothing matches, or the block matches more than one place. The message says what
            to change and, when something similar exists, shows it.
    """
    whole = _keepends(text.replace("\r\n", "\n"))
    part = _keepends(search)
    new = _keepends(replace)
    if not "".join(part).strip():
        raise EditBlockError("the SEARCH part is empty; copy the lines to replace from the file")
    variants = [(part, new)]
    trimmed = _strip_blank_edges(part)
    if trimmed and trimmed != part:
        variants.append((trimmed, _strip_blank_edges(new)))
    for p, n in variants:
        for finder in (_exact, _trailing_tolerant):
            hits = finder(whole, p)
            if hits:
                return _one(whole, hits, len(p), n, "")
    for p, n in variants:
        shifted = _indent_tolerant(whole, p)
        if shifted:
            return _one(whole, [s for s, _ in shifted], len(p), n, shifted[0][1])
    raise EditBlockError("the SEARCH part does not match the file." + did_you_mean(whole, part))


def _one(whole: list[str], starts: list[int], size: int, new: list[str], prefix: str) -> Located:
    if len(starts) > 1:
        shown = [s + 1 for s in starts[:5]]
        raise EditBlockError(
            f"the SEARCH part matches {len(starts)} places (starting at lines {shown}); "
            "add the lines around it so that it matches exactly one"
        )
    start = starts[0]
    shifted = [(prefix + x if x.strip() else x) for x in new] if prefix else new
    return Located(start, start + size, "".join(whole[start : start + size]), "".join(shifted))


def did_you_mean(whole: list[str], part: list[str]) -> str:
    """Show the lines of the file that look most like the block, so the model can copy them exactly."""
    size = len(part)
    if not size or not whole:
        return ""
    best_ratio, best_at = 0.0, -1
    target = "".join(part)
    for i in range(max(1, len(whole) - size + 1)):
        ratio = difflib.SequenceMatcher(None, "".join(whole[i : i + size]), target).ratio()
        if ratio > best_ratio:
            best_ratio, best_at = ratio, i
    if best_ratio < _SIMILAR_THRESHOLD:
        return ""
    chunk = "".join(whole[best_at : best_at + size])
    return f" Did you mean these lines (from line {best_at + 1})?\n{chunk}"
