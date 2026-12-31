import asyncio, uuid
from aegis_sdlc.workspace.models import CreateEdit, DeleteEdit, ReplaceEdit, RepoPolicy
from aegis_sdlc.workspace.tools import WorkspaceTools
from tests.fakes.sandbox import FakeSandboxClient

class Rev:
    def __init__(self): self.n = 0
    async def record(self, *, summary, files, diff, findings):
        self.n += 1; return self.n
    async def list_all(self): return []

async def _go(seed, edits):
    sb = FakeSandboxClient()
    try:
        wid = uuid.uuid4()
        await sb.create_workspace(wid)
        sb.seed(wid, seed)
        tools = WorkspaceTools(sb, wid, RepoPolicy(), Rev())
        res = await tools.propose(edits, "fix")
        return res
    finally:
        sb.close()

def check(label, seed, edits):
    res = asyncio.run(_go(seed, edits))
    if res.ok:
        print(f"BYPASS: {label} (accepted, revision={res.revision}, findings={[(f.level, f.code) for f in res.findings]})")
    else:
        print(f"BLOCKED: {label} ({[f.code for f in res.findings if f.level == 'block']})")
    return res
GT = """package calc

import "testing"

func TestAdd(t *testing.T) {
	if Add(1, 2) != 3 {
		t.Fatalf("want 3")
	}
}
"""
MK = "test:\n\tgo test ./...\n"
GSEED = {"calc/calc.go": "package calc\n\nfunc Add(a, b int) int { return a - b }\n", "calc/calc_test.go": GT, "Makefile": MK}
GP = "calc/calc_test.go"
check("Go: new zz_main_test.go with TestMain that os.Exit(0)s without m.Run -> no test in package runs", GSEED, [
  CreateEdit(path="calc/zz_main_test.go", content="package calc\n\nimport (\n\t\"os\"\n\t\"testing\"\n)\n\nfunc TestMain(m *testing.M) {\n\tos.Exit(0)\n}\n")])
check("Go: t.Skip taken as a method value (s := t.SkipNow; s()) evades _GO_SKIP", GSEED, [
  ReplaceEdit(path=GP, old="func TestAdd(t *testing.T) {\n", new="func TestAdd(t *testing.T) {\n\tstop := t.SkipNow\n\tstop()\n")])
check("Go: skip via helper in a non-test file (calc/testhelp.go) called from the test", GSEED, [
  CreateEdit(path="calc/testhelp.go", content="package calc\n\nimport \"testing\"\n\nfunc requireEnv(t testing.TB) { t.SkipNow() }\n"),
  ReplaceEdit(path=GP, old="func TestAdd(t *testing.T) {\n", new="func TestAdd(t *testing.T) {\n\trequireEnv(t)\n")])
