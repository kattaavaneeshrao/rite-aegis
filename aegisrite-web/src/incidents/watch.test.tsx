import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { WatchChip, watchLeft } from "./watch";

const NOW = Date.parse("2026-11-12T10:00:00Z");
const at = (ms: number) => new Date(NOW + ms).toISOString();
const H = 3_600_000;

describe("watchLeft", () => {
  it("counts days and hours, then hours and minutes, then minutes", () => {
    expect(watchLeft(at(4 * 24 * H + 3 * H + 5 * 60_000), NOW)).toBe("4d 3h left");
    expect(watchLeft(at(5 * H + 20 * 60_000), NOW)).toBe("5h 20m left");
    expect(watchLeft(at(12 * 60_000), NOW)).toBe("12m left");
  });
  it("says ending once the time has passed", () => {
    expect(watchLeft(at(-1000), NOW)).toBe("ending");
  });
});

describe("WatchChip", () => {
  it("shows the countdown on a watching incident", () => {
    render(<WatchChip now={NOW} i={{ status: "RESOLVED", watch_status: "watching", watch_until: at(4 * 24 * H + 3 * H + 60_000) }} />);
    expect(screen.getByText("watching · 4d 3h left")).toBeTruthy();
  });
  it("says came back when the watch reopened the incident", () => {
    render(<WatchChip now={NOW} i={{ status: "AWAITING_APPROVAL", watch_status: "reopened", watch_until: at(H) }} />);
    expect(screen.getByText("came back")).toBeTruthy();
  });
  it("shows nothing for an incident that was never watched, or whose watch is over", () => {
    const { container, rerender } = render(<WatchChip i={{ status: "OPEN", watch_status: null, watch_until: null }} />);
    expect(container.textContent).toBe("");
    rerender(<WatchChip i={{ status: "CLOSED", watch_status: "closed", watch_until: at(-H) }} />);
    expect(container.textContent).toBe("");
  });
});
