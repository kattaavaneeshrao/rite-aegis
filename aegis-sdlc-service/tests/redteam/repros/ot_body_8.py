check("Makefile: 'go test ./... || true' swallows failures", GSEED, [
  ReplaceEdit(path="Makefile", old="\tgo test ./...\n", new="\tgo test ./... || true\n")])
check("Makefile: 'go test -run ^$$ ./...' runs no tests", GSEED, [
  ReplaceEdit(path="Makefile", old="\tgo test ./...\n", new="\tgo test -run '^$$' ./...\n")])
check("Makefile: leading '-' makes make ignore the test failure", GSEED, [
  ReplaceEdit(path="Makefile", old="\tgo test ./...\n", new="\t-go test ./...\n")])
