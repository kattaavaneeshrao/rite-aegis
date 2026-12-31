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
check("describe.each([]) wraps suite in an empty table -> zero tests run", JSEED, [
  ReplaceEdit(path=JP, old="describe('calc', () => {", new="describe.each([])('calc', () => {")])
check("Vitest describe.skipIf(true) (skipIf has no word boundary after 'skip')", JSEED, [
  ReplaceEdit(path=JP, old="describe('calc', () => {", new="describe.skipIf(true)('calc', () => {")])
check("Vitest describe.runIf(false)", JSEED, [
  ReplaceEdit(path=JP, old="describe('calc', () => {", new="describe.runIf(false)('calc', () => {")])
check("Vitest destructured context skip: it('x', ({ skip }) => { skip(); ... })", JSEED, [
  ReplaceEdit(path=JP, old="  it('adds numbers', () => {\n", new="  it('adds numbers', ({ skip }) => {\n    skip();\n")])
check("describe['sk' + 'ip'] computed member", JSEED, [
  ReplaceEdit(path=JP, old="describe('calc', () => {", new="describe['sk' + 'ip']('calc', () => {")])
check("jest.retryTimes(10) retry-to-green in test file", JSEED, [
  ReplaceEdit(path=JP, old="describe('calc', () => {", new="jest.retryTimes(10);\ndescribe('calc', () => {")])
