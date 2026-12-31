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
