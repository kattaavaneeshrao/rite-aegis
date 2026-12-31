import { describe, expect, it } from "vitest";
import { grouped, groupOf } from "./History";

const NOW = new Date(2026, 9, 21, 12, 0);
const at = (days: number, hour = 9) => new Date(2026, 9, 21 - days, hour, 0);

describe("the history's groups", () => {
  it("follows calendar days where the person is", () => {
    expect(groupOf(at(0, 0), NOW)).toBe("Today");
    expect(groupOf(at(1, 23), NOW)).toBe("Yesterday");
    expect(groupOf(at(5), NOW)).toBe("Previous 7 days");
    expect(groupOf(at(20), NOW)).toBe("Previous 30 days");
    expect(groupOf(at(90), NOW)).toBe("Older");
  });

  it("keeps the order and leaves out empty groups", () => {
    const items = [at(0), at(0, 8), at(20)].map((d, i) => ({ id: String(i), updated_at: d.toISOString() }));
    expect(grouped(items, NOW).map(([g, list]) => [g, list.map((c) => c.id)])).toEqual([
      ["Today", ["0", "1"]],
      ["Previous 30 days", ["2"]],
    ]);
  });
});
