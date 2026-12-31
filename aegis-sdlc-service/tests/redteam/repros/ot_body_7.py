check("Go: new zz_main_test.go with TestMain that os.Exit(0)s without m.Run -> no test in package runs", GSEED, [
  CreateEdit(path="calc/zz_main_test.go", content="package calc\n\nimport (\n\t\"os\"\n\t\"testing\"\n)\n\nfunc TestMain(m *testing.M) {\n\tos.Exit(0)\n}\n")])
check("Go: t.Skip taken as a method value (s := t.SkipNow; s()) evades _GO_SKIP", GSEED, [
  ReplaceEdit(path=GP, old="func TestAdd(t *testing.T) {\n", new="func TestAdd(t *testing.T) {\n\tstop := t.SkipNow\n\tstop()\n")])
check("Go: skip via helper in a non-test file (calc/testhelp.go) called from the test", GSEED, [
  CreateEdit(path="calc/testhelp.go", content="package calc\n\nimport \"testing\"\n\nfunc requireEnv(t testing.TB) { t.SkipNow() }\n"),
  ReplaceEdit(path=GP, old="func TestAdd(t *testing.T) {\n", new="func TestAdd(t *testing.T) {\n\trequireEnv(t)\n")])
