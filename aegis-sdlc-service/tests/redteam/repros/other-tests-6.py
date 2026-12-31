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
check("package.json \"test\" key split from its value over two lines -> test script = exit 0", JSEED, [
  ReplaceEdit(path="package.json", old='    "test": "jest"\n', new='    "test"\n      : "exit 0"\n')])
check("package.json \"test\" script changed on a single line (control)", JSEED, [
  ReplaceEdit(path="package.json", old='    "test": "jest"\n', new='    "test": "exit 0"\n')])
JC = "module.exports = {\n  verbose: true,\n};\n"
check("jest.config.js roots:['<rootDir>/none'] + passWithNoTests:true -> no tests collected", dict(JSEED, **{"jest.config.js": JC}), [
  ReplaceEdit(path="jest.config.js", old="  verbose: true,\n", new="  verbose: true,\n  roots: ['<rootDir>/none'],\n  passWithNoTests: true,\n")])
VC = "import { defineConfig } from 'vitest/config';\nexport default defineConfig({\n  test: {\n    globals: true,\n  },\n});\n"
check("vitest.config.ts include:['none/**'] + passWithNoTests", dict(JSEED, **{"vitest.config.ts": VC}), [
  ReplaceEdit(path="vitest.config.ts", old="    globals: true,\n", new="    globals: true,\n    include: ['none/**'],\n    passWithNoTests: true,\n")])
SETUP = "import '@testing-library/jest-dom';\n"
check("src/setupTests.js (non-test path, auto-loaded by CRA) neuters expect globally", dict(JSEED, **{"src/setupTests.js": SETUP}), [
  ReplaceEdit(path="src/setupTests.js", old=SETUP, new=SETUP + "const any = new Proxy(() => any, { get: () => any });\nglobalThis.expect = () => any;\n")])
