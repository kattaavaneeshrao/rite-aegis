import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { CodeDiff } from "../api/types";
import { DiffViewer, diffLines, MAX_LINES_SHOWN, parseUnifiedDiff } from "./diff";

const GIT = `diff --git a/shop/total.py b/shop/total.py
index 83db48f..bf2a9c1 100644
--- a/shop/total.py
+++ b/shop/total.py
@@ -10,4 +10,5 @@ def total(items):
     seen = set()
-    for item in items:
+    for item in reversed(items):
         seen.add(item.sku)
+    return len(seen)
     # end
\\ No newline at end of file
diff --git a/tests/test_total.py b/tests/test_total.py
new file mode 100644
--- /dev/null
+++ b/tests/test_total.py
@@ -0,0 +1,2 @@
+def test_last_item_wins():
+    assert total([]) == 0
`;

describe("reading a unified diff", () => {
  it("splits it into files with their paths, statuses and counts", () => {
    const files = parseUnifiedDiff(GIT);
    expect(files.map((f) => [f.path, f.status, f.additions, f.deletions])).toEqual([
      ["shop/total.py", "modified", 2, 1],
      ["tests/test_total.py", "added", 2, 0],
    ]);
  });

  it("numbers the lines of a hunk, old on the left and new on the right", () => {
    const lines = diffLines(parseUnifiedDiff(GIT)[0]!.patch);
    expect(lines.map((l) => [l.kind, l.oldNo, l.newNo])).toEqual([
      ["hunk", null, null],
      ["ctx", 10, 10],
      ["del", 11, null],
      ["add", null, 11],
      ["ctx", 12, 12],
      ["add", null, 13],
      ["ctx", 13, 14],
      ["note", null, null],
    ]);
    expect(lines[3]!.text).toBe("    for item in reversed(items):");
  });

  it("takes a diff without git headers, and one without any file header, as files too", () => {
    const plain = parseUnifiedDiff("--- a/a.txt\n+++ b/a.txt\n@@ -1 +1 @@\n-one\n+two\n--- a/b.txt\n+++ b/b.txt\n@@ -1 +1,2 @@\n x\n+y\n");
    expect(plain.map((f) => [f.path, f.additions, f.deletions])).toEqual([
      ["a.txt", 1, 1],
      ["b.txt", 1, 0],
    ]);
    const bare = parseUnifiedDiff("@@ -1 +1 @@\n-one\n+two\n");
    expect(bare).toHaveLength(1);
    expect(bare[0]).toMatchObject({ path: "changes", additions: 1, deletions: 1 });
  });

  it("finds nothing in empty text", () => {
    expect(parseUnifiedDiff("")).toEqual([]);
    expect(parseUnifiedDiff("\n\n")).toEqual([]);
  });

  it("does not take an added line that looks like a header for the file's path", () => {
    const [file] = parseUnifiedDiff("diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n@@ -0,0 +1,2 @@\n+++ not a header\n+second\n");
    expect(file).toMatchObject({ path: "a.txt", additions: 2 });
  });
});

const diff = (over: Partial<CodeDiff> = {}): CodeDiff => ({ files: parseUnifiedDiff(GIT), truncated: false, ...over });

describe("the diff viewer", () => {
  it("summarises the change and lists every file with its counts", () => {
    render(<DiffViewer diff={diff()} />);
    expect(screen.getByText("2 files changed")).toBeTruthy();
    const first = screen.getByText("shop/total.py").closest("summary")!;
    expect(first.textContent).toContain("+2");
    expect(first.textContent).toContain("−1");
    const second = screen.getByText("tests/test_total.py").closest("summary")!;
    expect(within(second as HTMLElement).getByText("added")).toBeTruthy();
  });

  it("shows added and removed lines as rows of their own kind, as text", () => {
    const { container } = render(<DiffViewer diff={diff()} />);
    const table = screen.getByRole("table", { name: "Changes in shop/total.py" });
    expect(table.querySelectorAll("tr.diff__row--add")).toHaveLength(2);
    expect(table.querySelectorAll("tr.diff__row--del")).toHaveLength(1);
    expect(table.querySelectorAll("tr.diff__row--hunk")).toHaveLength(1);
    expect(within(table).getByText("for item in reversed(items):")).toBeTruthy();
    // nothing in a diff becomes markup
    expect(container.querySelector("script")).toBeNull();
  });

  it("never turns the text of a diff into markup", () => {
    const evil = parseUnifiedDiff("diff --git a/x.html b/x.html\n--- a/x.html\n+++ b/x.html\n@@ -0,0 +1 @@\n+<img src=x onerror=alert(1)>\n");
    const { container } = render(<DiffViewer diff={{ files: evil, truncated: false }} />);
    expect(container.querySelector("img")).toBeNull();
    expect(container.textContent).toContain("<img src=x onerror=alert(1)>");
  });

  it("collapses and expands every file", () => {
    const { container } = render(<DiffViewer diff={diff()} />);
    const open = () => [...container.querySelectorAll("details")].map((d) => d.open);
    expect(open()).toEqual([true, true]);
    fireEvent.click(screen.getByRole("button", { name: "Collapse all" }));
    expect(open()).toEqual([false, false]);
    fireEvent.click(screen.getByRole("button", { name: "Expand all" }));
    expect(open()).toEqual([true, true]);
  });

  it("starts with only the first three files open when there are many", () => {
    const files = Array.from({ length: 5 }, (_, n) => parseUnifiedDiff(`diff --git a/f${n}.txt b/f${n}.txt\n--- a/f${n}.txt\n+++ b/f${n}.txt\n@@ -1 +1 @@\n-a\n+b\n`)[0]!);
    const { container } = render(<DiffViewer diff={{ files, truncated: false }} />);
    expect([...container.querySelectorAll("details")].map((d) => d.open)).toEqual([true, true, true, false, false]);
  });

  it("says when there is nothing to show yet, and when the service cut the diff short", () => {
    const { rerender } = render(<DiffViewer diff={{ files: [], truncated: false }} />);
    expect(screen.getByText("No changes yet.")).toBeTruthy();
    rerender(<DiffViewer diff={diff({ truncated: true })} />);
    expect(screen.getByText(/cut this diff short/)).toBeTruthy();
  });

  it("shows only the first lines of a very long file, and says how many are left", () => {
    const body = Array.from({ length: MAX_LINES_SHOWN + 5 }, (_, n) => `+line ${n}`).join("\n");
    const [file] = parseUnifiedDiff(`diff --git a/big.txt b/big.txt\n--- /dev/null\n+++ b/big.txt\n@@ -0,0 +1,${MAX_LINES_SHOWN + 5} @@\n${body}\n`);
    render(<DiffViewer diff={{ files: [file!], truncated: false }} />);
    expect(screen.getByText("6 more lines are in the merge request.")).toBeTruthy();
  });
});
