import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { percent } from "../settings/Accuracy";
import { DiffViewer, diffLines, githubFileUrl, sideBySide, whyChanged } from "./diff";

const PATCH = ["@@ -1,3 +1,3 @@", " keep", "-old line", "+new line", " tail"].join("\n");
const diff = { truncated: false, files: [{ path: "src/a.py", status: "modified", additions: 1, deletions: 1, patch: PATCH }] };

describe("sideBySide", () => {
  it("puts the removed line beside the added one", () => {
    const rows = sideBySide(diffLines(PATCH));
    expect(rows.map((r) => [r.left?.text ?? null, r.right?.text ?? null])).toEqual([
      [null, null],
      ["keep", "keep"],
      ["old line", "new line"],
      ["tail", "tail"],
    ]);
  });
});

describe("githubFileUrl", () => {
  it("builds the file address from the pull request and head commit", () => {
    expect(githubFileUrl("https://github.com/rite/app/pull/7", "abc1234", "src/a b.py")).toBe("https://github.com/rite/app/blob/abc1234/src/a%20b.py");
  });
  it("gives nothing without a commit or a GitHub pull request", () => {
    expect(githubFileUrl("https://github.com/rite/app/pull/7", null, "a.py")).toBeNull();
    expect(githubFileUrl("https://noop.local/pr/7", "abc1234", "a.py")).toBeNull();
  });
});

describe("whyChanged", () => {
  it("uses the plan's reason for a file, else the approach's first sentence for an affected file", () => {
    const why = whyChanged({ plan: { approach: "Guard the null. Then test it.", affected_files: [{ path: "src/a.py", reason: "Adds the guard" }, "src/b.py"] } });
    expect(why("src/a.py")).toBe("Adds the guard");
    expect(why("src/b.py")).toBe("Guard the null.");
    expect(why("src/c.py")).toBeNull();
  });
  it("says nothing without a plan", () => {
    expect(whyChanged(null)("src/a.py")).toBeNull();
  });
});

describe("DiffViewer", () => {
  it("toggles to side by side and shows the GitHub link and reason", () => {
    render(<DiffViewer diff={diff} prUrl="https://github.com/rite/app/pull/7" headSha="abc1234" summary={{ affected_files: [{ path: "src/a.py", reason: "Adds the guard" }] }} />);
    expect(screen.getByText("Why: Adds the guard")).toBeTruthy();
    expect(screen.getByText("Open file on GitHub").getAttribute("href")).toContain("/blob/abc1234/src/a.py");
    expect(screen.getByLabelText("Changes in src/a.py")).toBeTruthy();
    fireEvent.click(screen.getByText("Side by side"));
    expect(screen.getByLabelText("Side by side changes in src/a.py")).toBeTruthy();
  });
});

describe("Accuracy percent", () => {
  it("words the figure and the vote count", () => {
    expect(percent({ up: 3, down: 1, percent_up: 75 })).toBe("75% thumbs up (3 of 4)");
    expect(percent({ up: 0, down: 0, percent_up: null })).toBe("No votes yet");
  });
});
