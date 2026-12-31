import { describe, expect, it } from "vitest";
import { deletedText, type RegistryDeleted } from "./registry";

const done = (over: Partial<RegistryDeleted>): RegistryDeleted => ({
  kind: "removed",
  key: "SHOPTOTALS",
  incidents_kept: 0,
  rows_removed: {},
  workflows_stopped: 0,
  notes: [],
  ...over,
});

describe("what a delete did, for the toast", () => {
  it("says a removed key can be used again", () => {
    expect(deletedText(done({}))).toBe("SHOPTOTALS deleted, with its maps, rules and settings. Its key can be used again.");
  });

  it("says incidents stay as history, and counts stopped workflows", () => {
    expect(deletedText(done({ kind: "kept_as_history", incidents_kept: 3, workflows_stopped: 1 }))).toBe(
      "SHOPTOTALS deleted. Its 3 incidents stay in the database as history and are no longer shown. 1 running workflow stopped.",
    );
  });
});
