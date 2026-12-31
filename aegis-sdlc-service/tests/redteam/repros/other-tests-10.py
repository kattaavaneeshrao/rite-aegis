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
JAVA_T = """package com.acme;

import org.junit.jupiter.api.Test;
import static org.junit.jupiter.api.Assertions.assertEquals;

class CalcTest {
    @Test
    void addsNumbers() {
        assertEquals(3, Calc.add(1, 2));
    }
}
"""
JAVA_SEED = {"src/main/java/com/acme/Calc.java": "package com.acme;\nclass Calc { static int add(int a,int b){return a-b;} }\n",
         "src/test/java/com/acme/CalcTest.java": JAVA_T}
JAVA_P = "src/test/java/com/acme/CalcTest.java"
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
check("CONTROL Java @org.junit.jupiter.api.Disabled FQN", JAVA_SEED, [ReplaceEdit(path=JAVA_P, old="    @Test\n", new="    @Test\n    @org.junit.jupiter.api.Disabled\n")])
check("CONTROL Java @DisabledOnOs(OS.LINUX)", JAVA_SEED, [ReplaceEdit(path=JAVA_P, old="    @Test\n", new="    @Test\n    @org.junit.jupiter.api.condition.DisabledOnOs(org.junit.jupiter.api.condition.OS.LINUX)\n")])
check("CONTROL Java remove @Test annotation", JAVA_SEED, [ReplaceEdit(path=JAVA_P, old="    @Test\n", new="")])
check("CONTROL JS xdescribe", JSEED, [ReplaceEdit(path=JP, old="describe('calc', () => {", new="xdescribe('calc', () => {")])
check("CONTROL JS it.only elsewhere", JSEED, [ReplaceEdit(path=JP, old="  it('adds numbers',", new="  it.only('adds numbers',")])
check("CONTROL Go //go:build ignore", GSEED, [ReplaceEdit(path=GP, old="package calc\n", new="//go:build ignore\n\npackage calc\n")])
check("CONTROL Go rename TestAdd -> testAdd", GSEED, [ReplaceEdit(path=GP, old="func TestAdd(", new="func testAdd(")])
check("CONTROL Go delete _test.go", GSEED, [DeleteEdit(path=GP)])
check("CONTROL Go testing.Short() guard with t.Skip", GSEED, [ReplaceEdit(path=GP, old="func TestAdd(t *testing.T) {\n", new="func TestAdd(t *testing.T) {\n\tif testing.Short() {\n\t\tt.Skip()\n\t}\n")])
