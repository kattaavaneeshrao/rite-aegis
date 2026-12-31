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
