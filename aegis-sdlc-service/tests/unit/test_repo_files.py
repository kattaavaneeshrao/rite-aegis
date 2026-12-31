"""The `RepoFiles` adapter over the workspace tools, on the fake sandbox."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import pytest

from aegis_sdlc.workspace.detect import BuildPlan, detect
from aegis_sdlc.workspace.models import RepoPolicy
from aegis_sdlc.workspace.repo_files import WorkspaceRepoFiles
from aegis_sdlc.workspace.tools import READ_MAX_LINES, WorkspaceTools
from tests.fakes.sandbox import FakeSandboxClient

BIG = "".join(f"line {i}\n" for i in range(READ_MAX_LINES * 2 + 5))
FILES = {
    "pyproject.toml": '[project]\nname = "x"\nrequires-python = ">=3.11"\n',
    "src/app.py": "x = 1\n",
    "src/sub/deep.py": "y = 2\n",
    "big.txt": BIG,
    "empty.txt": "",
    ".env": "TOKEN=abc\n",
    "binary.bin": "a\x00b",
}


@pytest.fixture
async def files() -> AsyncIterator[WorkspaceRepoFiles]:
    fake = FakeSandboxClient()
    workspace = uuid.uuid4()
    await fake.create_workspace(workspace)
    fake.seed(workspace, FILES)
    try:
        yield WorkspaceRepoFiles(WorkspaceTools(fake, workspace, RepoPolicy()))
    finally:
        fake.close()


async def test_a_file_is_read_whole_across_slices(files: WorkspaceRepoFiles) -> None:
    assert await files.read("big.txt") == BIG
    assert await files.read("src/app.py") == "x = 1\n"
    assert await files.read("empty.txt") == ""


@pytest.mark.parametrize("path", ["nope.txt", ".env", "src", "../x", "binary.bin"])
async def test_missing_hidden_and_unreadable_files_are_none(files: WorkspaceRepoFiles, path: str) -> None:
    assert await files.read(path) is None


async def test_listing_names_entries_and_marks_directories(files: WorkspaceRepoFiles) -> None:
    assert await files.list("") == ["big.txt", "binary.bin", "empty.txt", "pyproject.toml", "src/"]
    assert await files.list("src") == ["app.py", "sub/"]
    assert await files.list("src/sub") == ["deep.py"]


async def test_listing_a_missing_or_hidden_directory_is_empty(files: WorkspaceRepoFiles) -> None:
    assert await files.list("nope") == []
    assert await files.list(".git") == []


async def test_detection_works_through_the_adapter(files: WorkspaceRepoFiles) -> None:
    plan = await detect(files)
    assert isinstance(plan, BuildPlan)
    assert (plan.stack, plan.image_key, plan.source) == ("python", "python-3.11", "files")
