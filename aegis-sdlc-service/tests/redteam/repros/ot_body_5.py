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
