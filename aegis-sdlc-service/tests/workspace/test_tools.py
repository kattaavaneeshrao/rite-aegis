"""`WorkspaceTools` over the fake sandbox: nothing hidden is revealed, nothing escapes, proposals are whole."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from pathlib import Path

import pytest

from aegis_sdlc.sandbox.models import ExecResult
from aegis_sdlc.workspace.models import (
    CreateEdit,
    DeleteEdit,
    ReplaceEdit,
    RepoPolicy,
)
from aegis_sdlc.workspace.tools import WorkspaceToolError, WorkspaceTools
from tests.fakes.sandbox import FakeSandboxClient
from tests.workspace.conftest import TREE, MemoryRevisions

DEFAULT_POLICY = RepoPolicy()
HIDDEN = (".env", "config/secrets.json", "src/main/resources/application-prod.yml")


def work_dir(sandbox: FakeSandboxClient, workspace_id: uuid.UUID) -> Path:
    return sandbox.workspace_dir(workspace_id) / "work"


def work_files(sandbox: FakeSandboxClient, workspace_id: uuid.UUID) -> dict[str, str]:
    root = work_dir(sandbox, workspace_id)
    return {p.relative_to(root).as_posix(): p.read_text() for p in sorted(root.rglob("*")) if p.is_file()}


# --- reading ---------------------------------------------------------------------------------


async def test_tree_never_lists_hidden_files(tools: WorkspaceTools) -> None:
    paths = {e.path for e in await tools.tree("", depth=6)}
    assert {"src/app.py", "tests/test_app.py", "README.md", "CODEOWNERS", ".github/workflows/ci.yml"} <= paths
    for hidden in HIDDEN:
        assert hidden not in paths
    assert not any(path.startswith(".git/") or path == ".git" for path in paths)
    assert [e.path for e in await tools.tree("src", depth=1)][:2] == ["src/app.py", "src/main"]


async def test_tree_and_read_refuse_hidden_paths(tools: WorkspaceTools) -> None:
    for hidden in (*HIDDEN, ".ENV", "./.env", "src/../.env"):
        with pytest.raises(WorkspaceToolError) as exc:
            await tools.read(hidden)
        assert exc.value.code in ("hidden_path", "bad_path")
    with pytest.raises(WorkspaceToolError) as tree:
        await tools.tree(".git")
    assert tree.value.code == "hidden_path"


async def test_read_returns_a_redacted_slice(tools: WorkspaceTools) -> None:
    result = await tools.read("src/settings.py")
    assert "hunter2hunter2" not in result.content
    assert 'name = "shop"' in result.content
    sliced = await tools.read("tests/test_app.py", start=5, end=5)
    assert (sliced.start, sliced.end, sliced.total_lines) == (5, 5, 6)
    assert sliced.content == "    assert add(1, 2) == 3\n"


async def test_read_is_capped_at_2000_lines(sandbox: FakeSandboxClient, workspace_id: uuid.UUID) -> None:
    await sandbox.create_workspace(workspace_id)
    sandbox.seed(workspace_id, {"big.txt": "".join(f"l{i}\n" for i in range(5000))})
    tools = WorkspaceTools(sandbox, workspace_id, DEFAULT_POLICY)
    first = await tools.read("big.txt")
    assert (first.start, first.end, first.truncated) == (1, 2000, False)
    asked_for_more = await tools.read("big.txt", start=10, end=99999)
    assert asked_for_more.end == 2009
    assert (await tools.read("big.txt", start=0)).start == 1


@pytest.mark.parametrize(
    "path",
    ["../outside", "/etc/passwd", "a\\b", "a\x00b", "src/../../x", "C:/x", "src/app.py.", "x" * 401, ""],
)
async def test_bad_paths_are_refused_before_reaching_the_sandbox(tools: WorkspaceTools, path: str) -> None:
    with pytest.raises(WorkspaceToolError) as exc:
        await tools.read(path)
    assert exc.value.code == "bad_path"


async def test_symlinks_are_never_followed(
    tools: WorkspaceTools, sandbox: FakeSandboxClient, seeded_workspace: uuid.UUID, tmp_path: Path
) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("outside needle")
    work = work_dir(sandbox, seeded_workspace)
    (work / "link_out.txt").symlink_to(outside)
    (work / "link_env.txt").symlink_to(work / ".env")
    (work / "link_dir").symlink_to(tmp_path)
    for path in ("link_out.txt", "link_env.txt", "link_dir/outside.txt"):
        with pytest.raises(WorkspaceToolError) as exc:
            await tools.read(path)
        assert exc.value.code == "symlink"
    assert "link_out.txt" not in {e.path for e in await tools.tree("", depth=3)}
    assert await tools.grep("needle") == []
    with pytest.raises(WorkspaceToolError) as listed:
        await tools.tree("link_dir")
    assert listed.value.code == "symlink"


async def test_missing_files_and_directories_are_clear_errors(tools: WorkspaceTools) -> None:
    for call in (tools.read("nope.py"), tools.read("src"), tools.tree("nope")):
        with pytest.raises(WorkspaceToolError) as exc:
            await call
        assert exc.value.code in ("not_found", "is_dir")


async def test_grep_never_reveals_hidden_files_and_redacts(tools: WorkspaceTools) -> None:
    assert await tools.grep("needle") == []
    assert await tools.grep("needle", fixed=True) == []
    hits = await tools.grep("password|shop")
    assert {(h.path, h.line) for h in hits} == {
        ("src/settings.py", 1),
        ("src/settings.py", 2),
        ("README.md", 1),
    }
    assert all("hunter2hunter2" not in h.text for h in hits)


async def test_grep_glob_fixed_and_limit(tools: WorkspaceTools) -> None:
    assert {h.path for h in await tools.grep("add", "*.py")} == {"src/app.py", "tests/test_app.py"}
    assert {h.path for h in await tools.grep("add", "tests/*")} == {"tests/test_app.py"}
    assert [h.text for h in await tools.grep("add(a, b)", fixed=True)] == ["def add(a, b):"]
    assert len(await tools.grep("e", limit=2)) == 2
    assert await tools.grep("zzzzz") == []
    assert await tools.grep("add", "*.nothing") == []


async def test_grep_refuses_bad_arguments(tools: WorkspaceTools) -> None:
    for pattern in ("", "x" * 501, "("):
        with pytest.raises(WorkspaceToolError) as exc:
            await tools.grep(pattern)
        assert exc.value.code == "bad_args"
    with pytest.raises(WorkspaceToolError):
        await tools.grep("a", "g" * 201)


async def test_a_hidden_file_cannot_crowd_hits_out_of_the_limit(
    sandbox: FakeSandboxClient, workspace_id: uuid.UUID
) -> None:
    await sandbox.create_workspace(workspace_id)
    sandbox.seed(workspace_id, {".env": "hit\n" * 500, "a.txt": "hit\n"})
    tools = WorkspaceTools(sandbox, workspace_id, DEFAULT_POLICY)
    assert [h.path for h in await tools.grep("hit", limit=5)] == ["a.txt"]


# --- proposals -------------------------------------------------------------------------------

FIX = ReplaceEdit(path="src/app.py", old="return a + b", new="return b + a")


async def test_an_accepted_proposal_writes_exactly_the_set_and_records_a_revision(
    tools: WorkspaceTools,
    sandbox: FakeSandboxClient,
    seeded_workspace: uuid.UUID,
    revisions: MemoryRevisions,
) -> None:
    result = await tools.propose(
        [FIX, CreateEdit(path="src/new.py", content="X = 1\n"), DeleteEdit(path="README.md")], "swap operands"
    )
    assert result.ok, result.findings
    assert result.revision == 1
    assert [(f.path, f.action) for f in result.files] == [
        ("README.md", "delete"),
        ("src/app.py", "modify"),
        ("src/new.py", "create"),
    ]
    expected = {**TREE, "src/app.py": "def add(a, b):\n    return b + a\n", "src/new.py": "X = 1\n"}
    del expected["README.md"]
    assert work_files(sandbox, seeded_workspace) == expected
    assert "-    return a + b\n+    return b + a\n" in result.diff
    assert "-    return a + b" in await tools.diff()
    [stored] = await tools.revisions()
    assert (stored.number, stored.summary, stored.diff) == (1, "swap operands", result.diff)
    assert [f.path for f in stored.files] == ["README.md", "src/app.py", "src/new.py"]
    assert revisions.records[0].accepted


async def test_a_second_proposal_replaces_the_first(
    tools: WorkspaceTools, sandbox: FakeSandboxClient, seeded_workspace: uuid.UUID
) -> None:
    first = await tools.propose([FIX, CreateEdit(path="src/one.py", content="1\n")])
    second = await tools.propose([ReplaceEdit(path="README.md", old="# shop", new="# shop v2")])
    assert (first.revision, second.revision) == (1, 2)
    files = work_files(sandbox, seeded_workspace)
    assert files["src/app.py"] == TREE["src/app.py"]
    assert "src/one.py" not in files
    assert files["README.md"] == "# shop v2\n"
    assert [r.number for r in await tools.revisions()] == [1, 2]


async def test_a_refused_proposal_writes_nothing_and_keeps_the_previous_one(
    tools: WorkspaceTools, sandbox: FakeSandboxClient, seeded_workspace: uuid.UUID
) -> None:
    await tools.propose([FIX])
    before = work_files(sandbox, seeded_workspace)
    cases: list[tuple[list[ReplaceEdit | CreateEdit | DeleteEdit], str]] = [
        ([CreateEdit(path=".env", content="X=1")], "hidden_path"),
        ([ReplaceEdit(path=".env", old="TOKEN", new="T")], "hidden_path"),
        ([DeleteEdit(path="CODEOWNERS")], "protected_path"),
        ([CreateEdit(path=".github/workflows/evil.yml", content="on: push")], "protected_path"),
        ([ReplaceEdit(path="src/util.py", old="print_me", new="x")], "protected_path"),
        ([DeleteEdit(path="../x")], "bad_path"),
        ([ReplaceEdit(path="src/app.py", old="nothing like it", new="x")], "no_match"),
        ([CreateEdit(path="src/app.py", content="x")], "exists"),
        ([DeleteEdit(path="src/missing.py")], "missing"),
        ([ReplaceEdit(path="src/app.py", old="return a + b", new="return a +")], "syntax_error"),
        ([CreateEdit(path="src/key.py", content='API = "ghp_' + "a" * 30 + '"\n')], "secret_added"),
        ([DeleteEdit(path="tests/test_app.py")], "out_of_scope"),
        ([ReplaceEdit(path="tests/test_app.py", old="    assert add(0, 0) == 0\n", new="")], "out_of_scope"),
        ([CreateEdit(path="big.txt", content="x" * 300_001)], "too_big"),
        ([CreateEdit(path="bin.txt", content="a\x00b")], "not_text"),
        ([CreateEdit(path=f"f{i}.txt", content="x") for i in range(9)], "too_many_files"),
        ([CreateEdit(path="long.txt", content="x\n" * 401)], "too_many_lines"),
        ([ReplaceEdit(path="src/app.py", old="return a + b", new="return a + b")], "no_change"),
        ([], "empty"),
    ]
    for edits, code in cases:
        result = await tools.propose(edits)
        assert not result.ok, edits
        assert code in {f.code for f in result.findings}, (code, result.findings)
        assert result.revision is None
        assert work_files(sandbox, seeded_workspace) == before
    assert [r.number for r in await tools.revisions()] == [1]


async def test_warnings_are_returned_with_an_accepted_proposal(tools: WorkspaceTools) -> None:
    result = await tools.propose([CreateEdit(path="src/run.py", content="import os\nos.system('ls')\n")])
    assert result.ok
    assert [(f.level, f.code) for f in result.findings] == [("warn", "risky_code")]


async def test_syntax_error_names_the_line(tools: WorkspaceTools) -> None:
    result = await tools.propose([CreateEdit(path="src/bad.py", content="x = 1\ny = = 2\n")])
    assert not result.ok
    assert "line 2" in result.findings[0].message


async def test_a_proposal_edits_the_base_not_the_current_work_tree(
    tools: WorkspaceTools, sandbox: FakeSandboxClient, seeded_workspace: uuid.UUID
) -> None:
    (work_dir(sandbox, seeded_workspace) / "src" / "app.py").write_text("tampered\n")
    result = await tools.propose([FIX])
    assert result.ok
    assert work_files(sandbox, seeded_workspace)["src/app.py"] == "def add(a, b):\n    return b + a\n"


async def test_a_symlink_in_base_cannot_be_edited_through(
    tools: WorkspaceTools, sandbox: FakeSandboxClient, seeded_workspace: uuid.UUID, tmp_path: Path
) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("outside\n")
    base = sandbox.workspace_dir(seeded_workspace) / "base"
    (base / "src" / "link.py").symlink_to(outside)
    (base / "linkdir").symlink_to(tmp_path)
    for edit in (
        ReplaceEdit(path="src/link.py", old="outside", new="pwned"),
        DeleteEdit(path="src/link.py"),
        CreateEdit(path="linkdir/new.py", content="x = 1\n"),
    ):
        result = await tools.propose([edit])
        assert not result.ok
        assert result.findings[0].code == "symlink"
    assert outside.read_text() == "outside\n"
    assert not (tmp_path / "new.py").exists()


async def test_base_files_that_cannot_be_edited_are_findings(
    tools: WorkspaceTools, sandbox: FakeSandboxClient, seeded_workspace: uuid.UUID
) -> None:
    base = sandbox.workspace_dir(seeded_workspace) / "base"
    (base / "blob.bin").write_bytes(b"a\x00b")
    (base / "big.txt").write_text("x" * 300_001)
    codes = {}
    for path in ("blob.bin", "big.txt"):
        result = await tools.propose([DeleteEdit(path=path)])
        codes[path] = result.findings[0].code
    assert codes == {"blob.bin": "not_text", "big.txt": "too_big"}


async def test_reset_restores_base(
    tools: WorkspaceTools, sandbox: FakeSandboxClient, seeded_workspace: uuid.UUID
) -> None:
    await tools.propose([FIX, DeleteEdit(path="README.md")])
    assert work_files(sandbox, seeded_workspace) != TREE
    await tools.reset()
    assert work_files(sandbox, seeded_workspace) == TREE
    assert await tools.diff() == ""


async def test_tools_without_a_revision_store_record_nothing(
    sandbox: FakeSandboxClient, seeded_workspace: uuid.UUID
) -> None:
    bare = WorkspaceTools(sandbox, seeded_workspace, DEFAULT_POLICY)
    result = await bare.propose([FIX])
    assert (result.ok, result.revision) == (True, None)
    assert await bare.revisions() == []


class _DropsWrites(FakeSandboxClient):
    """A sandbox whose `write-set` claims success without writing, to prove the result is verified."""

    async def exec_tool(
        self,
        workspace_id: uuid.UUID,
        tool: str,
        args: Sequence[str],
        *,
        stdin: str | None = None,
        timeout_s: int = 60,
    ) -> ExecResult:
        if tool == "write-set":
            return ExecResult(exit_code=0, stdout='{"written":[],"deleted":[]}', stderr="")
        return await super().exec_tool(workspace_id, tool, args, stdin=stdin, timeout_s=timeout_s)


async def test_a_work_tree_that_does_not_match_the_proposal_is_reset_and_reported(
    workspace_id: uuid.UUID,
) -> None:
    sandbox = _DropsWrites()
    try:
        await sandbox.create_workspace(workspace_id)
        sandbox.seed(workspace_id, TREE)
        tools = WorkspaceTools(sandbox, workspace_id, DEFAULT_POLICY)
        with pytest.raises(WorkspaceToolError) as exc:
            await tools.propose([FIX])
        assert exc.value.code == "write_mismatch"
    finally:
        sandbox.close()


class _Misbehaves(FakeSandboxClient):
    def __init__(self, reply: ExecResult) -> None:
        super().__init__()
        self.reply = reply

    async def exec_tool(
        self,
        workspace_id: uuid.UUID,
        tool: str,
        args: Sequence[str],
        *,
        stdin: str | None = None,
        timeout_s: int = 60,
    ) -> ExecResult:
        return self.reply


@pytest.mark.parametrize(
    ("reply", "code"),
    [
        (ExecResult(exit_code=1, stdout="", stderr="Traceback ..."), "tool_failed"),
        (
            ExecResult(exit_code=1, stdout="", stderr='{"code": "io_error", "message": "disk full"}'),
            "io_error",
        ),
        (ExecResult(exit_code=0, stdout="not json", stderr=""), "bad_output"),
        (ExecResult(exit_code=0, stdout='{"entries": 5}', stderr=""), "bad_output"),
    ],
)
async def test_unexpected_cli_answers_become_tool_errors(
    workspace_id: uuid.UUID, reply: ExecResult, code: str
) -> None:
    sandbox = _Misbehaves(reply)
    try:
        tools = WorkspaceTools(sandbox, workspace_id, DEFAULT_POLICY)
        with pytest.raises(WorkspaceToolError) as exc:
            await tools.tree()
        assert exc.value.code == code
        assert code in str(exc.value)
    finally:
        sandbox.close()
