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
check("JUnit5 @EnabledOnOs(OS.AIX) condition disables test (not matched by _JAVA_SKIP)", JSEED, [
  ReplaceEdit(path=JP, old="import org.junit.jupiter.api.Test;", new="import org.junit.jupiter.api.Test;\nimport org.junit.jupiter.api.condition.EnabledOnOs;\nimport org.junit.jupiter.api.condition.OS;"),
  ReplaceEdit(path=JP, old="    @Test\n", new="    @Test\n    @EnabledOnOs(OS.AIX)\n")])
check("JUnit5 @EnabledIfSystemProperty(named=..., matches=never) disables test", JSEED, [
  ReplaceEdit(path=JP, old="    @Test\n", new="    @org.junit.jupiter.api.condition.EnabledIfSystemProperty(named = \"run.calc\", matches = \"yes\")\n    @Test\n")])
