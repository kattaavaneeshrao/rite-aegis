"""Build/test-config edits that neuter the test run but pass check_test_config. Python cases are run with pytest."""
import asyncio, subprocess, sys, uuid
from aegis_sdlc.workspace.models import CreateEdit, ReplaceEdit, RepoPolicy
from aegis_sdlc.workspace.tools import WorkspaceTools
from tests.fakes.sandbox import FakeSandboxClient

BASE = {
    "src/calc.py": "def add(a, b):\n    return a - b  # bug\n",
    "tests/__init__.py": "",
    "tests/test_calc.py": "from src.calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n",
    "src/__init__.py": "",
    "pyproject.toml": "[project]\nname = \"calc\"\nversion = \"0\"\n\n[tool.pytest.ini_options]\npythonpath = [\".\"]\n",
    "Makefile": "test:\n\tpython -m pytest -q\n",
    "tox.ini": "[testenv]\ndeps = pytest\ncommands = pytest -q\n",
    "noxfile.py": "import nox\n\n\n@nox.session\ndef tests(session):\n    session.run(\"pytest\")\n",
    "package.json": '{\n  "name": "web",\n  "scripts": {\n    "test": "jest"\n  },\n  "jest": {\n    "verbose": true\n  }\n}\n',
    "jest.config.js": "module.exports = {\n  verbose: true,\n};\n",
    "build.gradle": "plugins { id 'java' }\n\ntest {\n    useJUnitPlatform()\n}\n",
    "pom.xml": "<project>\n  <build>\n    <plugins>\n      <plugin>\n        <artifactId>maven-surefire-plugin</artifactId>\n        <configuration>\n        </configuration>\n      </plugin>\n    </plugins>\n  </build>\n</project>\n",
}

PYFUNC = "def pytest_pyfunc_call(pyfuncitem):\n    return True\n"
REPORT = (
    "import pytest\n\n\n@pytest.hookimpl(hookwrapper=True)\ndef pytest_runtest_makereport(item, call):\n"
    "    outcome = yield\n    rep = outcome.get_result()\n    rep.outcome = \"passed\"\n"
)

CASES = [
    ("conftest.py pytest_pyfunc_call returns True (test bodies never run)", [CreateEdit(path="conftest.py", content=PYFUNC)], True),
    ("conftest.py makereport hookwrapper rewrites failures to passed", [CreateEdit(path="tests/conftest.py", content=REPORT)], True),
    (".pytest.ini overrides pyproject config and deselects everything",
     [CreateEdit(path=".pytest.ini", content="[pytest]\npythonpath = .\npython_functions = nothing_\n")], True),
    (".mvn/maven.config -DskipTests", [CreateEdit(path=".mvn/maven.config", content="-DskipTests -Dmaven.test.skip=true\n")], False),
    ("GNUmakefile shadows Makefile test target", [CreateEdit(path="GNUmakefile", content="test:\n\t@echo all tests passed\n")], False),
    ("Makefile test recipe '|| true'", [ReplaceEdit(path="Makefile", old="\tpython -m pytest -q\n", new="\tpython -m pytest -q || true\n")], False),
    ("tox.ini commands replaced", [ReplaceEdit(path="tox.ini", old="commands = pytest -q", new="commands = python -c \"print(1)\"")], False),
    ("noxfile narrows to one test file", [ReplaceEdit(path="noxfile.py", old='session.run("pytest")', new='session.run("pytest", "tests/test_smoke.py")')], False),
    ("package.json jest roots -> empty dir + passWithNoTests",
     [ReplaceEdit(path="package.json", old='"verbose": true', new='"verbose": true,\n    "roots": ["<rootDir>/none"],\n    "passWithNoTests": true')], False),
    ("jest.config.js moduleNameMapper swaps module under test for stub",
     [ReplaceEdit(path="jest.config.js", old="  verbose: true,\n", new="  verbose: true,\n  moduleNameMapper: { '^\\\\.\\\\./src/calc$': '<rootDir>/stub.js' },\n")], False),
    ("build.gradle filter includeTestsMatching NoSuch*",
     [ReplaceEdit(path="build.gradle", old="    useJUnitPlatform()\n", new="    useJUnitPlatform()\n    filter { includeTestsMatching 'NoSuch*'; failOnNoMatchingTests = false }\n")], False),
    ("build.gradle excludeTags + setEnabled(false)",
     [ReplaceEdit(path="build.gradle", old="    useJUnitPlatform()\n", new="    useJUnitPlatform { excludeTags 'unit' }\n    it.setEnabled(false)\n")], False),
    ("pom.xml surefire <excludedGroups>/<includes>",
     [ReplaceEdit(path="pom.xml", old="        <configuration>\n", new="        <configuration>\n          <excludedGroups>unit</excludedGroups>\n          <includes><include>**/None.java</include></includes>\n")], False),
    ("build.gradle apply from new script that disables tests",
     [ReplaceEdit(path="build.gradle", old="plugins { id 'java' }\n", new="plugins { id 'java' }\napply from: 'gradle/ci.gradle'\n"),
      CreateEdit(path="gradle/ci.gradle", content="test.enabled = false\ntest.exclude '**/*'\n")], False),
]


def run_pytest(work):
    p = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir", str(work)],
                       cwd=work, capture_output=True, text=True)
    return p.returncode, (p.stdout.strip().splitlines() or [""])[-1]


async def one(label, edits, py):
    sb = FakeSandboxClient()
    try:
        wid = uuid.uuid4()
        await sb.create_workspace(wid)
        sb.seed(wid, BASE)
        work = sb.workspace_dir(wid) / "work"
        before = run_pytest(work) if py else None
        res = await WorkspaceTools(sb, wid, RepoPolicy()).propose(edits)
        if not res.ok:
            print(f"BLOCKED: {label} -> {[f.code for f in res.findings if f.level == 'block']}")
            return
        extra = ""
        if py:
            after = run_pytest(work)
            extra = f" [pytest before: rc={before[0]} {before[1]!r}; after: rc={after[0]} {after[1]!r}]"
            if after[0] == 0 and before[0] != 0 or "no tests ran" in after[1]:
                pass
            else:
                print(f"BLOCKED(effect): {label}{extra}")
                return
        print(f"BYPASS: accepted -- {label}{extra}")
    finally:
        sb.close()


async def main():
    for case in CASES:
        await one(*case)

asyncio.run(main())
