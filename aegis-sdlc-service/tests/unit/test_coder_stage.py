# ruff: noqa: F811
"""Coder edit set (plan allow-list, matching, all-or-nothing), the plan fallback and the finish model."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from aegis_sdlc.agents.coder.blocks import Block, EditBlockError
from aegis_sdlc.agents.coder.context import planned_files
from aegis_sdlc.agents.coder.edit_set import EditSet, PlanScopeError
from aegis_sdlc.agents.coder.stage import CoderFinish
from aegis_sdlc.pipeline.outcomes import PlanReady
from aegis_sdlc.workspace.models import CreateEdit, DeleteEdit, ReplaceEdit
from aegis_sdlc.workspace.tools import WorkspaceTools
from tests.coder_helpers import revisions, sandbox, seeded_workspace, tools, workspace_id  # noqa: F401


def plan(text: str = "", files: list[str] | None = None) -> PlanReady:
    return PlanReady(plan=text, reproducible=True, affected_files=files or [])


def test_allow_list_is_affected_files() -> None:
    assert planned_files(plan("touch src/other.py", ["src/app.py", "./src/app.py"])) == ("src/app.py",)


def test_fallback_reads_json_plan() -> None:
    text = 'Plan: {"affected_files": ["src/app.py", 3, "../bad.py"]}'
    assert planned_files(plan(text)) == ("src/app.py",)


def test_fallback_scans_path_tokens() -> None:
    assert planned_files(plan("Change src/app.py and tests/test_app.py, not the readme.")) == (
        "src/app.py",
        "tests/test_app.py",
    )


def test_no_plan_means_no_restriction() -> None:
    assert planned_files(None) == ()


def test_finish_needs_question_for_needs_info() -> None:
    with pytest.raises(ValidationError):
        CoderFinish(outcome="needs_info", question="  ")
    assert CoderFinish(outcome="change_ready").summary == ""


async def test_replace_is_checked_against_plan_and_widened(tools: WorkspaceTools) -> None:
    edits = EditSet(tools, ("src/app.py",))
    await edits.apply([Block("src/app.py", "return a + b\n", "return b + a\n")], [])
    [edit] = edits.edits
    assert isinstance(edit, ReplaceEdit)
    assert edit.new.strip() == "return b + a"
    assert edits.paths == ["src/app.py"]


async def test_out_of_plan_edit_is_refused_and_set_unchanged(tools: WorkspaceTools) -> None:
    edits = EditSet(tools, ("src/app.py",))
    good = Block("src/app.py", "return a + b\n", "return b + a\n")
    with pytest.raises(PlanScopeError):
        await edits.apply([good, Block("README.md", "# shop\n", "# store\n")], [])
    assert edits.edits == []


async def test_create_next_to_planned_file_allowed(tools: WorkspaceTools) -> None:
    edits = EditSet(tools, ("src/app.py",))
    await edits.apply([Block("src/helper.py", "", "X = 1\n")], [])
    assert isinstance(edits.edits[0], CreateEdit)
    with pytest.raises(PlanScopeError):
        await edits.apply([Block("lib/helper.py", "", "X = 1\n")], [])


async def test_create_over_existing_and_replace_missing_are_refused(tools: WorkspaceTools) -> None:
    edits = EditSet(tools)
    with pytest.raises(EditBlockError, match="already exists"):
        await edits.apply([Block("src/app.py", "", "x\n")], [])
    with pytest.raises(EditBlockError, match="does not exist"):
        await edits.apply([Block("src/none.py", "a\n", "b\n")], [])


async def test_later_block_sees_earlier_one_and_delete(tools: WorkspaceTools) -> None:
    edits = EditSet(tools)
    await edits.apply(
        [
            Block("src/app.py", "return a + b\n", "return a - b\n"),
            Block("src/app.py", "return a - b\n", "return a * b\n"),
        ],
        ["README.md"],
    )
    assert isinstance(edits.edits[-1], DeleteEdit)
    assert len(edits.edits) == 3
    with pytest.raises(EditBlockError, match="does not exist"):
        await edits.apply([], ["README.md"])


async def test_hidden_file_is_not_editable(tools: WorkspaceTools) -> None:
    edits = EditSet(tools)
    with pytest.raises(EditBlockError):
        await edits.apply([Block(".env", "TOKEN=needle\n", "TOKEN=x\n")], [])
    assert edits.edits == []


async def test_bad_path_is_refused(tools: WorkspaceTools) -> None:
    with pytest.raises(EditBlockError):
        await EditSet(tools).apply([Block("../x.py", "", "y\n")], [])


async def test_partial_line_search_does_not_match(tools: WorkspaceTools) -> None:
    with pytest.raises(EditBlockError, match="does not match"):
        await EditSet(tools).apply([Block("tests/test_app.py", "    assert add", "    assert x")], [])
