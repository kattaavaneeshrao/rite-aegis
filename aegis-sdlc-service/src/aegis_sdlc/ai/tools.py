"""Tool definitions the loop offers a model, and the shared workspace toolbox.

Tool design (numbered windows of about 100 lines, compact search output) follows SWE-agent's `tools/windowed`
and `tools/search` (MIT, see `THIRD_PARTY_NOTICES.d/loop.md`); no code is copied. Every tool reaches the
workspace only through `WorkspaceTools`, so the edit policy, redaction and syntax check always apply.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, Field

from aegis_sdlc.workspace.models import Edit, ProposalResult, TreeEntry
from aegis_sdlc.workspace.tools import WorkspaceTools

FINISH = "finish"
_MAX_HITS_SHOWN = 60
_MAX_ENTRIES_SHOWN = 300


@dataclass(frozen=True)
class ToolResult:
    """What a handler returns.

    Attributes:
        text: The observation shown to the model (the loop redacts and truncates it).
        refused: The policy or syntax check refused the action. It uses no round and is counted by the loop.
        error: The call failed for another reason (bad path, missing file).
    """

    text: str
    refused: bool = False
    error: bool = False


@dataclass(frozen=True)
class ToolSpec:
    """One tool: its name, what the model is told, the pydantic model of its args, the handler and its time limit."""

    name: str
    description: str
    args: type[BaseModel]
    handler: Callable[[Any], Awaitable[ToolResult]]
    # a tool that legitimately takes long (a test run) sets its own limit; None uses the loop's `tool_timeout_s`
    timeout_s: float | None = None


class ListFilesArgs(BaseModel):
    path: str = Field(default="", description="directory, relative to the repository root ('' is the root)")
    depth: int = Field(default=2, ge=1, le=6)


class ViewArgs(BaseModel):
    path: str
    start: int = Field(default=1, ge=1, description="first line of the window (1-based)")


class SearchArgs(BaseModel):
    pattern: str = Field(min_length=1, max_length=500)
    glob: str | None = Field(default=None, max_length=200, description="only paths matching, e.g. 'src/*.py'")
    fixed: bool = Field(default=False, description="treat the pattern as plain text")


class ProposeEditsArgs(BaseModel):
    edits: list[Edit] = Field(
        min_length=1, max_length=100, description="the WHOLE edit set; it replaces the last one"
    )
    summary: str = Field(default="", max_length=2000)


def _format_entries(entries: Sequence[TreeEntry]) -> str:
    rows = [f"{e.path}{'/' if e.type == 'dir' else ''}" for e in entries[:_MAX_ENTRIES_SHOWN]]
    more = len(entries) - len(rows)
    return "\n".join(rows) + (f"\n... {more} more entries" if more > 0 else "") if rows else "(empty)"


def format_proposal(result: ProposalResult) -> ToolResult:
    """A proposal result as an observation: accepted files and warnings, or the refusal reasons."""
    lines: list[str] = []
    if result.ok:
        lines.append(
            "ACCEPTED. Files: "
            + ", ".join(f"{f.action} {f.path} (+{f.added}/-{f.removed})" for f in result.files)
        )
    else:
        lines.append("REFUSED. Nothing was written. Fix these and propose the whole edit set again:")
    lines.extend(
        f"- [{f.level}] {f.code}: {f.message}" + (f" ({f.path})" if f.path else "") for f in result.findings
    )
    return ToolResult("\n".join(lines), refused=not result.ok)


def workspace_toolbox(
    tools: WorkspaceTools, *, scope: Literal["coder", "qa"] | None, window: int = 100
) -> list[ToolSpec]:
    """The shared tools over one workspace: `list_files`, `view`, `search` and, with a scope, `propose_edits`.

    Args:
        tools: The workspace tools of this work item.
        scope: Who may propose edits (`coder` or `qa`), or None for a read-only stage.
        window: Lines per `view` call.
    """

    async def list_files(args: ListFilesArgs) -> ToolResult:
        return ToolResult(_format_entries(await tools.tree(args.path, args.depth)))

    async def view(args: ViewArgs) -> ToolResult:
        got = await tools.read(args.path, args.start, args.start + window - 1)
        rows = got.content.splitlines()
        numbered = "\n".join(f"{got.start + i:>6} | {line}" for i, line in enumerate(rows))
        head = f"[{got.path}: lines {got.start}-{got.end} of {got.total_lines}]"
        tail = f"\n[more below: view start={got.end + 1}]" if got.end < got.total_lines else ""
        return ToolResult(f"{head}\n{numbered}{tail}")

    async def search(args: SearchArgs) -> ToolResult:
        hits = await tools.grep(args.pattern, args.glob, fixed=args.fixed)
        if not hits:
            return ToolResult("no matches")
        rows = [f"{h.path}:{h.line}: {h.text.strip()}" for h in hits[:_MAX_HITS_SHOWN]]
        more = len(hits) - len(rows)
        return ToolResult(
            "\n".join(rows) + (f"\n... {more} more matches; narrow the pattern or glob" if more else "")
        )

    specs = [
        ToolSpec("list_files", "List files and directories under a path.", ListFilesArgs, list_files),
        ToolSpec("view", f"Show a numbered window of {window} lines of one file.", ViewArgs, view),
        ToolSpec(
            "search",
            "Search the repository for a regular expression; returns path:line: text.",
            SearchArgs,
            search,
        ),
    ]
    if scope is not None:

        async def propose_edits(args: ProposeEditsArgs) -> ToolResult:
            return format_proposal(await tools.propose(args.edits, args.summary, scope=scope))

        specs.append(
            ToolSpec(
                "propose_edits",
                "Propose the complete set of edits (replace {path,old,new}, create {path,content}, delete {path}). "
                "'old' must appear exactly once. It is checked as a whole and written only if nothing blocks.",
                ProposeEditsArgs,
                propose_edits,
            )
        )
    return specs
