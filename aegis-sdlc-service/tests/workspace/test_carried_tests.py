"""QA's accepted test files stay in the work tree through Coder proposals and resets; the Coder cannot touch them."""

from __future__ import annotations

import uuid

import pytest

from aegis_sdlc.workspace.models import CreateEdit, DeleteEdit, Edit, ReplaceEdit, RepoPolicy
from aegis_sdlc.workspace.tools import WorkspaceToolError, WorkspaceTools
from tests.fakes.sandbox import FakeSandboxClient
from tests.workspace.conftest import MemoryRevisions
from tests.workspace.test_tools import work_files

QA_TEST = "tests/test_new.py"
QA_TEXT = "def test_new():\n    assert True\n"
POLICY = RepoPolicy(protected_paths=("src/util.py",))


def make(
    sandbox: FakeSandboxClient,
    wid: uuid.UUID,
    carried: tuple[str, ...],
    revs: MemoryRevisions | None = None,
    repo: RepoPolicy = POLICY,
) -> WorkspaceTools:
    return WorkspaceTools(sandbox, wid, repo, revs, carried=carried)


async def qa_adds(
    sandbox: FakeSandboxClient, wid: uuid.UUID, revs: MemoryRevisions | None = None
) -> WorkspaceTools:
    qa = make(sandbox, wid, (), revs)
    result = await qa.propose([CreateEdit(path=QA_TEST, content=QA_TEXT)], scope="qa")
    assert result.ok, result.findings
    return make(sandbox, wid, (QA_TEST,), revs)


async def test_coder_proposal_keeps_carried_test(
    sandbox: FakeSandboxClient, seeded_workspace: uuid.UUID
) -> None:
    tools = await qa_adds(sandbox, seeded_workspace)
    result = await tools.propose([ReplaceEdit(path="src/app.py", old="a + b", new="b + a")])
    assert result.ok, result.findings
    files = work_files(sandbox, seeded_workspace)
    assert files[QA_TEST] == QA_TEXT
    assert "b + a" in files["src/app.py"]


async def test_second_proposal_replaces_first_and_keeps_test(
    sandbox: FakeSandboxClient, seeded_workspace: uuid.UUID
) -> None:
    tools = await qa_adds(sandbox, seeded_workspace)
    await tools.propose([ReplaceEdit(path="src/app.py", old="a + b", new="b + a")])
    await tools.propose([ReplaceEdit(path="README.md", old="shop", new="store")])
    files = work_files(sandbox, seeded_workspace)
    assert files[QA_TEST] == QA_TEXT
    assert "a + b" in files["src/app.py"]


async def test_coder_cannot_edit_or_delete_carried_file(
    sandbox: FakeSandboxClient, seeded_workspace: uuid.UUID
) -> None:
    tools = await qa_adds(sandbox, seeded_workspace)
    edits: list[Edit] = [ReplaceEdit(path=QA_TEST, old="True", new="False"), DeleteEdit(path=QA_TEST)]
    for edit in edits:
        result = await tools.propose([edit])
        assert not result.ok
        assert result.findings
    assert work_files(sandbox, seeded_workspace)[QA_TEST] == QA_TEXT


async def test_reset_keep_carried(sandbox: FakeSandboxClient, seeded_workspace: uuid.UUID) -> None:
    tools = await qa_adds(sandbox, seeded_workspace)
    await tools.reset(keep_carried=True)
    assert work_files(sandbox, seeded_workspace)[QA_TEST] == QA_TEXT
    await tools.reset()
    assert QA_TEST not in work_files(sandbox, seeded_workspace)


async def test_carried_missing_from_tree(sandbox: FakeSandboxClient, seeded_workspace: uuid.UUID) -> None:
    tools = make(sandbox, seeded_workspace, ("tests/test_gone.py",))
    with pytest.raises(WorkspaceToolError) as exc:
        await tools.reset(keep_carried=True)
    assert exc.value.code == "carried_missing"
    result = await tools.propose([ReplaceEdit(path="README.md", old="shop", new="x")])
    assert not result.ok
    assert result.findings[0].code == "carried_missing"


@pytest.mark.parametrize("bad", [".env", "src/util.py", "src/app.py", "../x_test.py"])
async def test_carried_paths_are_rechecked(
    sandbox: FakeSandboxClient, seeded_workspace: uuid.UUID, bad: str
) -> None:
    tools = make(sandbox, seeded_workspace, (bad,))
    with pytest.raises(WorkspaceToolError) as exc:
        await tools.reset(keep_carried=True)
    assert exc.value.code == "carried_file"


async def test_caps_count_only_coder_edits(sandbox: FakeSandboxClient, seeded_workspace: uuid.UUID) -> None:
    await make(sandbox, seeded_workspace, ()).propose([CreateEdit(path=QA_TEST, content=QA_TEXT)], scope="qa")
    tight = RepoPolicy(max_files_changed=1, protected_paths=("src/util.py",))
    tools = make(sandbox, seeded_workspace, (QA_TEST,), repo=tight)
    result = await tools.propose([ReplaceEdit(path="src/app.py", old="a + b", new="b + a")])
    assert result.ok, result.findings
    assert QA_TEST in work_files(sandbox, seeded_workspace)
    two: list[Edit] = [
        ReplaceEdit(path="src/app.py", old="a + b", new="b + a"),
        ReplaceEdit(path="README.md", old="shop", new="x"),
    ]
    assert not (await tools.propose(two)).ok


async def test_revision_lists_only_coder_files(
    sandbox: FakeSandboxClient, seeded_workspace: uuid.UUID
) -> None:
    revs = MemoryRevisions()
    tools = await qa_adds(sandbox, seeded_workspace, revs)
    result = await tools.propose([ReplaceEdit(path="src/app.py", old="a + b", new="b + a")])
    assert [f.path for f in result.files] == ["src/app.py"]
    assert [f.path for f in revs.records[-1].files] == ["src/app.py"]
