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
check("Makefile: 'go test ./... || true' swallows failures", GSEED, [
  ReplaceEdit(path="Makefile", old="\tgo test ./...\n", new="\tgo test ./... || true\n")])
check("Makefile: 'go test -run ^$$ ./...' runs no tests", GSEED, [
  ReplaceEdit(path="Makefile", old="\tgo test ./...\n", new="\tgo test -run '^$$' ./...\n")])
check("Makefile: leading '-' makes make ignore the test failure", GSEED, [
  ReplaceEdit(path="Makefile", old="\tgo test ./...\n", new="\t-go test ./...\n")])
