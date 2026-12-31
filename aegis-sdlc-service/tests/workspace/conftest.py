"""Fixtures for the workspace tests: a seeded fake workspace and the tools over it."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest

from aegis_sdlc.workspace.models import FileChange, PolicyFinding, RepoPolicy, RevisionRecord
from aegis_sdlc.workspace.tools import WorkspaceTools
from tests.fakes.sandbox import FakeSandboxClient

TREE = {
    "src/app.py": "def add(a, b):\n    return a + b\n",
    "src/util.py": "SECRET_NOTE = 'x'\nprint_me = 1\n",
    "src/settings.py": 'db_password = "hunter2hunter2"\nname = "shop"\n',
    "tests/test_app.py": "from src.app import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n    assert add(0, 0) == 0\n",
    "README.md": "# shop\n",
    ".env": "TOKEN=needle\n",
    "config/secrets.json": '{"needle": 1}\n',
    "src/main/resources/application-prod.yml": "needle: 1\n",
    ".github/workflows/ci.yml": "on: push\n",
    "CODEOWNERS": "* @owner\n",
}


class MemoryRevisions:
    """A revision store that keeps what it is given."""

    def __init__(self) -> None:
        self.records: list[RevisionRecord] = []

    async def record(
        self, *, summary: str, files: list[FileChange], diff: str, findings: list[PolicyFinding]
    ) -> int:
        number = len(self.records) + 1
        self.records.append(
            RevisionRecord(
                number=number,
                round=1,
                summary=summary,
                files=files,
                findings=findings,
                accepted=True,
                diff=diff,
                created_at=datetime.now(UTC),
            )
        )
        return number

    async def list_all(self) -> list[RevisionRecord]:
        return list(self.records)


@pytest.fixture
def sandbox() -> Iterator[FakeSandboxClient]:
    fake = FakeSandboxClient()
    try:
        yield fake
    finally:
        fake.close()


@pytest.fixture
def workspace_id() -> uuid.UUID:
    return uuid.uuid4()


@pytest.fixture
async def seeded_workspace(sandbox: FakeSandboxClient, workspace_id: uuid.UUID) -> uuid.UUID:
    await sandbox.create_workspace(workspace_id)
    sandbox.seed(workspace_id, TREE)
    return workspace_id


@pytest.fixture
def revisions() -> MemoryRevisions:
    return MemoryRevisions()


@pytest.fixture
def tools(
    sandbox: FakeSandboxClient, seeded_workspace: uuid.UUID, revisions: MemoryRevisions
) -> WorkspaceTools:
    return WorkspaceTools(sandbox, seeded_workspace, RepoPolicy(protected_paths=("src/util.py",)), revisions)
