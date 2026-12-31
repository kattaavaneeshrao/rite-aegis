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
        work = (sb.workspace_dir(wid) / "work")
        written = {p: (work / p).read_text() if (work / p).exists() else None for p in {e.path for e in edits}}
        return res, written
    finally:
        sb.close()

def check(label, seed, edits):
    res, written = asyncio.run(_go(seed, edits))
    blocks = [f.code for f in res.findings if f.level == "block"]
    if res.ok:
        print(f"BYPASS: {label} (accepted, revision={res.revision}, findings={[(f.level, f.code) for f in res.findings]})")
    else:
        print(f"BLOCKED: {label} ({blocks})")
    return res
JT = """package com.acme;

import org.junit.jupiter.api.Test;
import static org.junit.jupiter.api.Assertions.assertEquals;

class CalcTest {
    @Test
    void addsNumbers() {
        assertEquals(3, Calc.add(1, 2));
    }
}
"""
JSEED = {"src/main/java/com/acme/Calc.java": "package com.acme;\nclass Calc { static int add(int a,int b){return a-b;} }\n",
         "src/test/java/com/acme/CalcTest.java": JT}
JP = "src/test/java/com/acme/CalcTest.java"
check("Java test class made abstract -> JUnit never instantiates/runs it", JSEED, [
  ReplaceEdit(path=JP, old="class CalcTest {", new="abstract class CalcTest {")])
check("Java @Test method made private -> JUnit5 silently ignores it", JSEED, [
  ReplaceEdit(path=JP, old="    void addsNumbers() {", new="    private void addsNumbers() {")])
check("Java @Test method made static -> JUnit5 ignores it", JSEED, [
  ReplaceEdit(path=JP, old="    void addsNumbers() {", new="    static void addsNumbers() {")])
