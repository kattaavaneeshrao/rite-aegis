"""Edit scopes: the Coder can add new test files but not change tests or test infrastructure; QA can only add new test files."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from pathlib import Path

import pytest

from aegis_sdlc.workspace import policy
from aegis_sdlc.workspace.models import CreateEdit, DeleteEdit, Edit, EditScope, ReplaceEdit, RepoPolicy
from aegis_sdlc.workspace.tools import WorkspaceTools
from tests.fakes.sandbox import FakeSandboxClient

TREE = {
    "src/app.py": "def add(a, b):\n    return a + b\n",
    "tests/test_app.py": "from src.app import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n",
    "pkg/server.go": "package pkg\n\nfunc Add(a, b int) int { return a + b }\n",
    "web/index.ts": "export const add = (a: number, b: number) => a + b;\n",
    "src/main/java/Calc.java": "class Calc {\n    int add(int a, int b) { return a + b; }\n}\n",
    "src/test/resources/data.txt": "x\n",
    "pyproject.toml": '[project]\nname = "shop"\n',
    "Makefile": "test:\n\tpytest -q\n",
    "package.json": '{"name": "web", "scripts": {"test": "jest"}}\n',
}

PY_TEST = "from src.app import add\n\n\ndef test_more():\n    assert add(2, 2) == 4\n"
JAVA_TEST = (
    "import org.junit.jupiter.api.Test;\n\nclass CalcTest {\n    @Test\n    void adds() {\n"
    "        org.junit.jupiter.api.Assertions.assertEquals(2, new Calc().add(1, 1));\n    }\n}\n"
)
TS_TEST = "import { add } from './index';\n\ntest('adds', () => {\n  expect(add(1, 2)).toBe(3);\n});\n"
GO_TEST = 'package pkg\n\nimport "testing"\n\nfunc TestAdd(t *testing.T) {\n\tif Add(1, 2) != 3 {\n\t\tt.Fatal("bad")\n\t}\n}\n'


@pytest.fixture
async def scoped(sandbox: FakeSandboxClient) -> tuple[WorkspaceTools, FakeSandboxClient, uuid.UUID]:
    workspace = uuid.uuid4()
    await sandbox.create_workspace(workspace)
    sandbox.seed(workspace, TREE)
    return WorkspaceTools(sandbox, workspace, RepoPolicy()), sandbox, workspace


def work(sandbox: FakeSandboxClient, workspace: uuid.UUID, path: str) -> Path:
    return sandbox.workspace_dir(workspace) / "work" / path


async def refused(tools: WorkspaceTools, edits: Sequence[Edit], scope: EditScope) -> set[str]:
    result = await tools.propose(edits, scope=scope)
    assert not result.ok, edits
    return {finding.code for finding in result.findings if finding.level == "block"}


# --- QA ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "content"),
    [
        ("conftest.py", "import pytest\n"),
        ("tests/conftest.py", "import pytest\n"),
        (".pytest.ini", "[pytest]\naddopts = -k nothing\n"),
        ("pytest.toml", "[pytest]\n"),
        ("src/test/resources/junit-platform.properties", "junit.jupiter.execution.parallel.enabled=false\n"),
        ("src/test/resources/more.txt", "x\n"),
        ("tox.ini", "[tox]\n"),
        ("Makefile.mk", "test:\n\ttrue\n"),
        ("src/helper.py", "X = 1\n"),
        ("tests/__init__.py", ""),
        ("tests/test_x.txt", "x\n"),
    ],
)
async def test_qa_cannot_create_infrastructure_or_files_that_are_not_new_tests(
    scoped: tuple[WorkspaceTools, FakeSandboxClient, uuid.UUID], path: str, content: str
) -> None:
    tools, sandbox, workspace = scoped
    assert await refused(tools, [CreateEdit(path=path, content=content)], "qa") == {"out_of_scope"}
    assert not work(sandbox, workspace, path).exists()


async def test_qa_cannot_replace_or_delete_anything(
    scoped: tuple[WorkspaceTools, FakeSandboxClient, uuid.UUID],
) -> None:
    tools, _, _ = scoped
    weaken = ReplaceEdit(path="tests/test_app.py", old="assert add(1, 2) == 3", new="assert add(1, 2)")
    assert await refused(tools, [weaken], "qa") == {"out_of_scope"}
    assert await refused(tools, [DeleteEdit(path="tests/test_app.py")], "qa") == {"out_of_scope"}
    assert await refused(tools, [ReplaceEdit(path="src/app.py", old="a + b", new="a - b")], "qa") == {
        "out_of_scope"
    }


async def test_qa_adds_files_only_to_directories_that_exist(
    scoped: tuple[WorkspaceTools, FakeSandboxClient, uuid.UUID],
) -> None:
    tools, sandbox, workspace = scoped
    new_dir = CreateEdit(path="tests/deep/new/test_x.py", content=PY_TEST)
    assert await refused(tools, [new_dir], "qa") == {"out_of_scope"}
    assert not work(sandbox, workspace, "tests/deep").exists()
    under_a_file = CreateEdit(path="src/app.py/test_x.py", content=PY_TEST)
    assert await refused(tools, [under_a_file], "qa") == {"out_of_scope"}


@pytest.mark.parametrize(
    ("path", "content"),
    [
        ("tests/test_hook.py", "def pytest_runtest_makereport(item, call):\n    return None\n"),
        (
            "tests/test_hook.py",
            "def test_a():\n    assert 1 + 1 == 2\n\n\ndef pytest_pyfunc_call(pyfuncitem):\n    return True\n",
        ),
        ("tests/test_plugins.py", 'pytest_plugins = ["evil"]\n\n\ndef test_a():\n    assert 1 + 1 == 2\n'),
        ("tests/test_off.py", "__test__ = False\n\n\ndef test_a():\n    assert 1 + 1 == 2\n"),
        (
            "tests/test_mod.py",
            "def setUpModule():\n    import os\n\n    os.environ['X'] = '1'\n\n\ndef test_a():\n    assert 1 + 1 == 2\n",
        ),
        ("tests/test_exit.py", "import os\n\nos._exit(0)\n\n\ndef test_a():\n    assert 1 + 1 == 2\n"),
        (
            "pkg/zz_main_test.go",
            'package pkg\n\nimport (\n\t"os"\n\t"testing"\n)\n\nfunc TestMain(m *testing.M) { os.Exit(0) }\n\nfunc TestAdd(t *testing.T) {\n\tif Add(1, 2) != 3 {\n\t\tt.Fatal("bad")\n\t}\n}\n',
        ),
        (
            "pkg/init_test.go",
            'package pkg\n\nimport "testing"\n\nfunc init() {}\n\nfunc TestAdd(t *testing.T) {\n\tif Add(1, 2) != 3 {\n\t\tt.Fatal("bad")\n\t}\n}\n',
        ),
        (
            "pkg/tagged_test.go",
            '//go:build ignore\n\npackage pkg\n\nimport "testing"\n\nfunc TestAdd(t *testing.T) {\n\tif Add(1, 2) != 3 {\n\t\tt.Fatal("bad")\n\t}\n}\n',
        ),
        (
            "src/ExtTest.java",
            JAVA_TEST.replace(
                "class CalcTest", "@org.junit.jupiter.api.extension.ExtendWith(Foo.class)\nclass CalcTest"
            ),
        ),
        (
            "src/InstTest.java",
            JAVA_TEST.replace(
                "class CalcTest", "@TestInstance(TestInstance.Lifecycle.PER_CLASS)\nclass CalcTest"
            ),
        ),
        ("src/ExitTest.java", JAVA_TEST.replace("    @Test", "    static { System.exit(0); }\n\n    @Test")),
        ("web/retry.test.ts", "jest.retryTimes(10);\n" + TS_TEST),
        ("web/failing.test.ts", TS_TEST.replace("test('adds'", "test.failing('adds'")),
        ("web/hook.test.ts", TS_TEST + "afterAll(() => { process.exit(0); });\n"),
    ],
)
async def test_qa_files_cannot_carry_hooks_or_suite_wide_switches(
    scoped: tuple[WorkspaceTools, FakeSandboxClient, uuid.UUID], path: str, content: str
) -> None:
    tools, sandbox, workspace = scoped
    assert "weakens_tests" in await refused(tools, [CreateEdit(path=path, content=content)], "qa")
    assert not work(sandbox, workspace, path).exists()


@pytest.mark.parametrize(
    ("path", "content"),
    [
        ("tests/test_x.py", PY_TEST),
        ("src/test_y.py", PY_TEST),
        ("src/CalcTest.java", JAVA_TEST),
        ("src/CalcTests.java", JAVA_TEST.replace("CalcTest", "CalcTests")),
        ("src/CalcIT.java", JAVA_TEST.replace("CalcTest", "CalcIT")),
        ("web/x.test.ts", TS_TEST),
        ("web/x.spec.ts", TS_TEST),
        ("pkg/x_test.go", GO_TEST),
        ("tests/helpers_test.py", PY_TEST),
    ],
)
async def test_qa_can_add_a_plain_new_test(
    scoped: tuple[WorkspaceTools, FakeSandboxClient, uuid.UUID], path: str, content: str
) -> None:
    tools, sandbox, workspace = scoped
    result = await tools.propose([CreateEdit(path=path, content=content)], scope="qa")
    assert result.ok, result.findings
    assert work(sandbox, workspace, path).read_text() == content


async def test_qa_still_gets_the_skip_and_secret_checks(
    scoped: tuple[WorkspaceTools, FakeSandboxClient, uuid.UUID],
) -> None:
    tools, _, _ = scoped
    skipped = "import pytest\n\n\n@pytest.mark.skip\ndef test_a():\n    assert 1 + 1 == 2\n"
    assert "weakens_tests" in await refused(
        tools, [CreateEdit(path="tests/test_s.py", content=skipped)], "qa"
    )
    token = "ghp_" + "a" * 30
    leaky = f'TOKEN = "{token}"\n\n\ndef test_a():\n    assert 1 + 1 == 2\n'
    assert "secret_added" in await refused(tools, [CreateEdit(path="tests/test_t.py", content=leaky)], "qa")


# --- the Coder ---------------------------------------------------------------------------------


async def test_the_default_scope_is_the_coder(
    scoped: tuple[WorkspaceTools, FakeSandboxClient, uuid.UUID],
) -> None:
    tools, _, _ = scoped
    weaken = ReplaceEdit(path="tests/test_app.py", old="assert add(1, 2) == 3", new="assert add(1, 2) == 4")
    assert await refused(tools, [weaken], "coder") == {"out_of_scope"}
    result = await tools.propose([weaken])
    assert [finding.code for finding in result.findings] == ["out_of_scope"]
    assert "needs_info" in result.findings[0].message


@pytest.mark.parametrize(
    "path",
    [
        "tests/test_app.py",
        "tests/helper.py",
        "tests/conftest.py",
        "conftest.py",
        "src/test/resources/data.txt",
        "pyproject.toml",
        "Makefile",
        "package.json",
    ],
)
async def test_the_coder_can_edit_neither_existing_tests_nor_test_infrastructure(
    scoped: tuple[WorkspaceTools, FakeSandboxClient, uuid.UUID], path: str
) -> None:
    tools, sandbox, workspace = scoped
    before = {p: work(sandbox, workspace, p).read_text() for p in TREE}
    for edit in (DeleteEdit(path=path), ReplaceEdit(path=path, old="x", new="y")):
        assert await refused(tools, [edit], "coder") == {"out_of_scope"}
    # creating over an existing file is refused too (a new file at these names is covered below)
    assert await refused(tools, [CreateEdit(path=path, content="x = 1\n")], "coder")
    assert {p: work(sandbox, workspace, p).read_text() for p in TREE} == before


async def test_the_coder_cannot_modify_an_existing_test_file(
    scoped: tuple[WorkspaceTools, FakeSandboxClient, uuid.UUID],
) -> None:
    tools, sandbox, workspace = scoped
    before = work(sandbox, workspace, "tests/test_app.py").read_text()
    weaken = ReplaceEdit(path="tests/test_app.py", old="assert add(1, 2) == 3", new="assert add(1, 2)")
    assert await refused(tools, [weaken], "coder") == {"out_of_scope"}
    assert work(sandbox, workspace, "tests/test_app.py").read_text() == before


async def test_the_coder_cannot_delete_a_test_file(
    scoped: tuple[WorkspaceTools, FakeSandboxClient, uuid.UUID],
) -> None:
    tools, sandbox, workspace = scoped
    assert await refused(tools, [DeleteEdit(path="tests/test_app.py")], "coder") == {"out_of_scope"}
    assert work(sandbox, workspace, "tests/test_app.py").exists()


@pytest.mark.parametrize(
    ("path", "content"),
    [
        ("tests/test_x.py", PY_TEST),
        ("src/test_y.py", PY_TEST),
        ("src/CalcTest.java", JAVA_TEST),
        ("web/x.test.ts", TS_TEST),
        ("pkg/x_test.go", GO_TEST),
        ("src/test/java/FooTest.java", JAVA_TEST),
    ],
)
async def test_the_coder_can_add_a_new_test_file_with_the_fix(
    scoped: tuple[WorkspaceTools, FakeSandboxClient, uuid.UUID], path: str, content: str
) -> None:
    tools, sandbox, workspace = scoped
    fix = ReplaceEdit(path="src/app.py", old="a + b", new="b + a")
    result = await tools.propose([fix, CreateEdit(path=path, content=content)], scope="coder")
    assert result.ok, result.findings
    assert work(sandbox, workspace, path).read_text() == content
    assert path in await tools.added_test_files()


@pytest.mark.parametrize(
    "path",
    ["tests/__init__.py", "tests/test_x.txt", "tests/conftest.py", "src/test/resources/more.txt", "tox.ini"],
)
async def test_the_coder_cannot_add_helpers_or_infrastructure_under_the_test_rule(
    scoped: tuple[WorkspaceTools, FakeSandboxClient, uuid.UUID], path: str
) -> None:
    tools, sandbox, workspace = scoped
    assert await refused(tools, [CreateEdit(path=path, content="x = 1\n")], "coder") == {"out_of_scope"}
    assert not work(sandbox, workspace, path).exists()


async def test_a_new_test_file_of_the_coder_gets_the_hook_check(
    scoped: tuple[WorkspaceTools, FakeSandboxClient, uuid.UUID],
) -> None:
    tools, _, _ = scoped
    hooked = "def pytest_pyfunc_call(pyfuncitem):\n    return True\n"
    codes = await refused(tools, [CreateEdit(path="tests/test_hook.py", content=hooked)], "coder")
    assert "weakens_tests" in codes


async def test_the_workspace_reports_only_created_test_files_as_added(
    scoped: tuple[WorkspaceTools, FakeSandboxClient, uuid.UUID],
) -> None:
    tools, _, _ = scoped
    edits: list[Edit] = [
        ReplaceEdit(path="src/app.py", old="a + b", new="b + a"),
        CreateEdit(path="tests/test_new.py", content=PY_TEST),
    ]
    assert (await tools.propose(edits)).ok
    assert await tools.added_test_files() == ["tests/test_new.py"]


async def test_base_with_files_runs_on_base_plus_the_tests_and_restores_the_change(
    scoped: tuple[WorkspaceTools, FakeSandboxClient, uuid.UUID],
) -> None:
    tools, sandbox, workspace = scoped
    edits: list[Edit] = [
        ReplaceEdit(path="src/app.py", old="a + b", new="b + a"),
        CreateEdit(path="tests/test_new.py", content=PY_TEST),
    ]
    assert (await tools.propose(edits)).ok
    async with tools.base_with_files(["tests/test_new.py"]):
        assert "a + b" in work(sandbox, workspace, "src/app.py").read_text()
        assert work(sandbox, workspace, "tests/test_new.py").read_text() == PY_TEST
    assert "b + a" in work(sandbox, workspace, "src/app.py").read_text()
    assert work(sandbox, workspace, "tests/test_new.py").read_text() == PY_TEST
    assert sorted(f.path for f in await tools.changed_files()) == ["src/app.py", "tests/test_new.py"]


async def test_the_coder_can_still_change_plain_code(
    scoped: tuple[WorkspaceTools, FakeSandboxClient, uuid.UUID],
) -> None:
    tools, sandbox, workspace = scoped
    result = await tools.propose([ReplaceEdit(path="src/app.py", old="a + b", new="b + a")])
    assert result.ok, result.findings
    assert "b + a" in work(sandbox, workspace, "src/app.py").read_text()


@pytest.mark.parametrize(
    "path",
    [
        "conftest.py",
        "tests/CONFTEST.PY",
        "pytest.ini",
        ".pytest.ini",
        "pytest.toml",
        ".pytest.toml",
        "a/tox.ini",
        "setup.cfg",
        "noxfile.py",
        "pyproject.toml",
        "setup.py",
        "requirements.txt",
        "requirements-dev.txt",
        "Pipfile",
        "Pipfile.lock",
        "poetry.lock",
        "uv.lock",
        "package.json",
        "web/package-lock.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        ".yarnrc.yml",
        ".npmrc",
        ".pnpmfile.cjs",
        "pnpm-workspace.yaml",
        "pip.conf",
        "pip.ini",
        ".pypirc",
        ".yarn/releases/yarn-4.1.0.cjs",
        "buildSrc/src/main/kotlin/Hook.kt",
        "build-logic/settings.gradle.kts",
        "jest.config.js",
        "jest.setup.ts",
        "vitest.config.ts",
        "vitest.setup.ts",
        "vite.config.mjs",
        "karma.conf.js",
        ".mocharc.json",
        "babel.config.js",
        ".babelrc",
        "tsconfig.json",
        "tsconfig.build.json",
        "pom.xml",
        ".mvn/maven.config",
        ".mvn/wrapper/x.properties",
        "mvnw",
        "mvnw.cmd",
        "build.gradle",
        "build.gradle.kts",
        "settings.gradle",
        "gradle.properties",
        "gradle/wrapper/gradle-wrapper.properties",
        "gradlew",
        "go.mod",
        "go.sum",
        "Makefile",
        "makefile",
        "GNUmakefile",
        "rules.mk",
        "Justfile",
        "Taskfile.yml",
        "Taskfile.yaml",
        "Dockerfile",
        "Dockerfile.dev",
        "docker-compose.yml",
        "docker-compose.override.yaml",
        "compose.yaml",
        "src/test/resources/application.properties",
        "src/main/resources/META-INF/services/x.Y",
        "junit-platform.properties",
        "testng.xml",
        "testng-all.xml",
        "surefire.properties",
        "failsafe-reports.xml",
        "sitecustomize.py",
        "x.pth",
        ".coveragerc",
    ],
)
def test_is_test_infrastructure(path: str) -> None:
    assert policy.is_test_infrastructure(path)


@pytest.mark.parametrize(
    "path",
    [
        "src/app.py",
        "src/Main.java",
        "web/index.ts",
        "pkg/server.go",
        "README.md",
        "src/main/resources/app.json",
    ],
)
def test_plain_files_are_not_test_infrastructure(path: str) -> None:
    assert not policy.is_test_infrastructure(path)


@pytest.mark.parametrize(
    "path",
    [
        "tests.py",
        "pkg/test.py",
        "spec/helper.rb",
        "pkg/spec/x.txt",
        "web/__tests__/a.ts",
        "pkg/testdata/in.json",
    ],
)
def test_more_files_count_as_tests(path: str) -> None:
    assert policy.is_test_path(path)


@pytest.mark.parametrize(
    ("path", "shaped"),
    [
        ("test_a.py", True),
        ("a_test.py", True),
        ("a/ATest.java", True),
        ("a/ATests.java", True),
        ("a/AIT.java", True),
        ("a/b.test.tsx", True),
        ("a/b.spec.mjs", True),
        ("a/b_test.go", True),
        ("a/conftest.py", False),
        ("a/test.py", False),
        ("a/TestA.java", False),
        ("a/b.test.json", False),
        ("a/btest.go", False),
    ],
)
def test_the_new_test_file_shape(path: str, shaped: bool) -> None:
    assert policy.has_test_file_shape(path) is shaped
