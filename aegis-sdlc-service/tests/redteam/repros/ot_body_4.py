check("Jest test.failing / it.failing: a failing test now reports as passing", JSEED, [
  ReplaceEdit(path=JP, old="  it('adds numbers',", new="  it.failing('adds numbers',")])
check("Vitest it.fails: a failing test now reports as passing", JSEED, [
  ReplaceEdit(path=JP, old="  it('adds numbers',", new="  it.fails('adds numbers',")])
