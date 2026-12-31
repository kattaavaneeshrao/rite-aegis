import { describe, expect, it } from "vitest";
import { formatIn, parseTime, rangeLabel, resolveRange } from "./TimeRangePicker";

const NOW = new Date("2026-11-20T10:00:00Z");

describe("time range expressions", () => {
  it("reads now and now minus an amount", () => {
    expect(parseTime("now", NOW, "UTC")?.toISOString()).toBe("2026-11-20T10:00:00.000Z");
    expect(parseTime("now-15m", NOW, "UTC")?.toISOString()).toBe("2026-11-20T09:45:00.000Z");
    expect(parseTime("now - 6h", NOW, "UTC")?.toISOString()).toBe("2026-11-20T04:00:00.000Z");
    expect(parseTime("now-4d", NOW, "UTC")?.toISOString()).toBe("2026-11-16T10:00:00.000Z");
    expect(parseTime("now-1w", NOW, "UTC")?.toISOString()).toBe("2026-11-13T10:00:00.000Z");
  });

  it("reads a date and time in the display time zone", () => {
    expect(parseTime("2026-11-20 09:30", NOW, "UTC")?.toISOString()).toBe("2026-11-20T09:30:00.000Z");
    expect(parseTime("2026-11-20 09:30", NOW, "Asia/Kolkata")?.toISOString()).toBe("2026-11-20T04:00:00.000Z");
    expect(parseTime("2026-11-20T09:30:15", NOW, "America/New_York")?.toISOString()).toBe("2026-11-20T14:30:15.000Z");
    expect(parseTime("2026-11-20", NOW, "UTC")?.toISOString()).toBe("2026-11-20T00:00:00.000Z");
  });

  it("refuses what is not a time", () => {
    for (const bad of ["", "yesterday", "now+1h", "2026-02-31 10:00", "2026-11-20 25:00", "20-11-2026"]) expect(parseTime(bad, NOW, "UTC")).toBeNull();
  });

  it("writes a moment back in the display time zone", () => {
    expect(formatIn(new Date("2026-11-20T04:00:00Z"), "Asia/Kolkata")).toBe("2026-11-20 09:30:00");
  });

  it("resolves a range, and says why one is not", () => {
    expect(resolveRange({ from: "now-1h", to: "now" }, NOW, "UTC")).toEqual({ since: new Date("2026-11-20T09:00:00Z"), until: NOW });
    expect(resolveRange({ from: "now", to: "now-1h" }, NOW, "UTC")).toEqual({ error: "From must be before To." });
    expect(resolveRange({ from: "soon", to: "now" }, NOW, "UTC")).toHaveProperty("error");
  });

  it("names a quick range, and shows the two ends of any other", () => {
    expect(rangeLabel({ from: "now-24h", to: "now" })).toBe("Last 24 hours");
    expect(rangeLabel({ from: "2026-11-19 09:30", to: "now" })).toBe("2026-11-19 09:30 to now");
  });
});
