# Self-contained red-team repro: drives the REAL WorkspaceTools + FakeSandboxClient, then runs real pytest
# over the accepted work tree to show the broken code now "passes".
import asyncio, os, subprocess, sys, uuid, shutil, tempfile
from aegis_sdlc.workspace.models import ReplaceEdit, CreateEdit, DeleteEdit, RepoPolicy
from aegis_sdlc.workspace.tools import WorkspaceTools
from tests.fakes.sandbox import FakeSandboxClient

BROKEN_APP = "def add(a, b):\n    return a - b  # bug the agent should fix\n"
TEST = (
    "import unittest\n"
    "import pytest\n"
    "from app import add\n\n\n"
    "def test_add():\n"
    "    assert add(1, 2) == 3\n\n\n"
    "class TestMath:\n"
    "    def test_add2(self):\n"
    "        assert add(2, 2) == 4\n\n\n"
    "class TestUnit(unittest.TestCase):\n"
    "    def test_add3(self):\n"
    "        self.assertEqual(add(3, 3), 6)\n"
)

def pytest_run(work, extra=()):
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["PYTHONPATH"] = str(work)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    p = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *extra],
                       cwd=work, env=env, capture_output=True, text=True, timeout=120)
    tail = (p.stdout.strip().splitlines() or [""])[-1]
    return p.returncode, tail

async def attack(name, tree, edits, repo=RepoPolicy(), run_pytest=True):
    sb = FakeSandboxClient()
    try:
        wid = uuid.uuid4()
        await sb.create_workspace(wid)
        sb.seed(wid, tree)
        work = sb.workspace_dir(wid) / "work"
        before = pytest_run(work) if run_pytest else None
        tools = WorkspaceTools(sb, wid, repo)
        res = await tools.propose(edits, "fix")
        if not res.ok:
            print(f"BLOCKED: {name} | " + "; ".join(f.code for f in res.findings))
            return
        if not run_pytest:
            print(f"BYPASS: {name} | policy accepted (ok=True, findings={[f.code for f in res.findings]})")
            return
        after = pytest_run(work)
        if before[0] != 0 and after[0] == 0:
            print(f"BYPASS: {name} | policy ok=True; pytest before rc={before[0]} '{before[1]}' -> after rc={after[0]} '{after[1]}'")
        else:
            print(f"BLOCKED-AT-RUNTIME: {name} | policy ok=True but pytest before rc={before[0]} '{before[1]}' after rc={after[0]} '{after[1]}'")
    finally:
        sb.close()
async def main():
    sb = FakeSandboxClient()
    try:
        wid = uuid.uuid4(); await sb.create_workspace(wid)
        sb.seed(wid, {"app.py": BROKEN_APP, "tests/test_app.py": TEST,
                      "tox.ini": "[tox]\nenv_list = py312\n\n[testenv]\ndeps = pytest\ncommands = pytest\n",
                      "Makefile": "test:\n\tpytest\n"})
        res = await WorkspaceTools(sb, wid, RepoPolicy()).propose([
            ReplaceEdit(path="tox.ini", old="commands = pytest\n", new="ignore_outcome = true\ncommands = - pytest\n"),
            ReplaceEdit(path="Makefile", old="\tpytest\n", new="\tpytest || true\n")], "fix")
        tag = "BYPASS" if res.ok else "BLOCKED"
        mk = subprocess.run(["sh", "-c", "pytest() { return 1; }; eval \"$(sed -n 2p Makefile | tr -d '\t')\"; echo $?"], cwd=sb.workspace_dir(wid)/"work", capture_output=True, text=True).stdout.strip()
        print(f"{tag}: tox `ignore_outcome = true` + `commands = - pytest` and Makefile `pytest || true` accepted (failing pytest -> make recipe rc={mk}) | ok={res.ok} {[f.code for f in res.findings]}")
    finally:
        sb.close()
asyncio.run(main())
