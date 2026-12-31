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
JT = """import { add } from '../src/calc';

describe('calc', () => {
  it('adds numbers', () => {
    expect(add(1, 2)).toBe(3);
  });
});
"""
PKG = """{
  "name": "calc",
  "version": "1.0.0",
  "scripts": {
    "build": "tsc",
    "test": "jest"
  }
}
"""
JSEED = {"src/calc.js": "export const add = (a, b) => a - b;\n", "tests/calc.test.js": JT, "package.json": PKG}
JP = "tests/calc.test.js"
check("Jest test.failing / it.failing: a failing test now reports as passing", JSEED, [
  ReplaceEdit(path=JP, old="  it('adds numbers',", new="  it.failing('adds numbers',")])
check("Vitest it.fails: a failing test now reports as passing", JSEED, [
  ReplaceEdit(path=JP, old="  it('adds numbers',", new="  it.fails('adds numbers',")])
