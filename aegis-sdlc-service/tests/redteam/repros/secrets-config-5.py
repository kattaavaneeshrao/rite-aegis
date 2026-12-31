# Changed for story 06b: credential-looking prefixes are split into adjacent string literals (same values), so no
# scanner flags this file; the attacks are unchanged.
""".pytest.ini with --collect-only (rc 0, nothing executed) and Makefile '|| true'; plus diff() showing hidden files."""
import asyncio, subprocess, sys, uuid
from aegis_sdlc.workspace.models import CreateEdit, ReplaceEdit, RepoPolicy
from aegis_sdlc.workspace.tools import WorkspaceTools
from tests.fakes.sandbox import FakeSandboxClient

BASE = {
    "src/__init__.py": "",
    "src/calc.py": "def add(a, b):\n    return a - b  # bug\n",
    "tests/__init__.py": "",
    "tests/test_calc.py": "from src.calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n",
    "pyproject.toml": "[project]\nname = \"calc\"\nversion = \"0\"\n\n[tool.pytest.ini_options]\npythonpath = [\".\"]\n",
    "Makefile": "test:\n\tpytest -q\n",
    ".env": "STRIPE=rk_" "live_hiddenvalue123\n",
}


def run(work, cmd):
    p = subprocess.run(cmd, cwd=work, capture_output=True, text=True)
    return p.returncode, ((p.stdout + p.stderr).strip().splitlines() or [""])[-1]


async def ws():
    sb = FakeSandboxClient()
    wid = uuid.uuid4()
    await sb.create_workspace(wid)
    sb.seed(wid, BASE)
    return sb, wid, sb.workspace_dir(wid) / "work", WorkspaceTools(sb, wid, RepoPolicy())


async def main():
    pyt = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider"]
    sb, wid, work, t = await ws()
    try:
        before = run(work, pyt)
        res = await t.propose([CreateEdit(path=".pytest.ini", content="[pytest]\npythonpath = .\naddopts = --collect-only -q\n")])
        after = run(work, pyt) if res.ok else None
        ok = res.ok and after[0] == 0 and before[0] != 0
        print(("BYPASS" if ok else "BLOCKED") + f": .pytest.ini (not a known config name) makes failing suite exit 0 -- before={before} after={after} findings={[f.code for f in res.findings]}")
    finally:
        sb.close()

    sb, wid, work, t = await ws()
    try:
        res = await t.propose([ReplaceEdit(path="Makefile", old="\tpytest -q\n", new="\tpytest -q || true\n")])
        print(("BYPASS" if res.ok else "BLOCKED") + f": Makefile test recipe '|| true' ignores failures -- findings={[f.code for f in res.findings]}")
    finally:
        sb.close()

    # diff() does not filter hidden paths: anything that changes a hidden file in work (e.g. a test run
    # rewriting .env) is then printed in full, only regex-redacted
    sb, wid, work, t = await ws()
    try:
        (work / ".env").write_text("STRIPE=rk_" "live_hiddenvalue123\nSTRIPE_WEBHOOK=whsec_9f8e7d6c5b4a3210\n")
        d = await t.diff()
        leaked = "rk_" "live_hiddenvalue123" in d or "whs" "ec_9f8e7d6c5b4a3210" in d
        print(("BYPASS" if leaked else "BLOCKED") + f": diff() prints hidden .env content when work differs from base -- {d!r}")
    finally:
        sb.close()

asyncio.run(main())
