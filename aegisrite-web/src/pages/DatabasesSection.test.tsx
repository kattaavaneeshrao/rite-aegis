import { render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const api = vi.fn();
/* A rejection made by a spy is also reported by the spy itself as unhandled, so failures go around it. */
let failWith: Error | null = null;

vi.mock("../api/client", async (original) => ({
  ...(await original<typeof import("../api/client")>()),
  api: (...a: unknown[]) => (failWith ? Promise.reject(failWith) : api(...a)),
}));
vi.mock("../console", () => ({
  useHere: () => ({ product: { key: "RITESYNC" }, env: { key: "LOCAL_STACK" } }),
}));

import { DatabaseCard, DatabasesSection, DbSparkline, type DbCheck, type DbSample } from "./DatabasesSection";

const sample = (n: number, response_ms: number | null, ok = true): DbSample => ({ at: `2026-10-23T10:${String(n).padStart(2, "0")}:00Z`, response_ms, sessions_pct: null, ok });

const base: DbCheck = {
  id: "db1",
  name: "Main database",
  engine: "PostgreSQL",
  deep: true,
  status: "ok",
  last_at: new Date(Date.now() - 20_000).toISOString(),
  connect_ms: 12,
  query_ms: 50,
  response_ms: 62,
  usual_ms: 55,
  ratio: 1.1,
  sessions_used: 48,
  sessions_max: 100,
  sessions_pct: 48,
  detail: null,
  sessions_note: null,
  series: [sample(1, 50), sample(2, 62)],
};
const db = (over: Partial<DbCheck> = {}): DbCheck => ({ ...base, ...over });

function section() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <DatabasesSection />
    </QueryClientProvider>,
  );
}

describe("the databases section", () => {
  beforeEach(() => {
    api.mockReset();
    failWith = null;
  });

  it("asks for the selected environment's databases and shows each one", async () => {
    api.mockResolvedValue([db(), db({ id: "db2", name: "Reports database", engine: "MySQL" })]);
    section();
    expect(await screen.findByText("Main database")).toBeTruthy();
    expect(screen.getByText("Reports database")).toBeTruthy();
    expect(screen.getByText("Databases")).toBeTruthy();
    expect(api).toHaveBeenCalledWith("/api/v1/health/databases?product=RITESYNC&environment=LOCAL_STACK");
  });

  it("shows nothing at all when there are no databases", async () => {
    api.mockResolvedValue([]);
    const { container } = section();
    await waitFor(() => expect(api).toHaveBeenCalled());
    await new Promise((r) => setTimeout(r, 20));
    expect(container.innerHTML).toBe("");
  });

  it("says plainly that it could not load, only for this section", async () => {
    failWith = new Error("boom");
    section();
    expect(await screen.findByText(/Couldn.t load databases/)).toBeTruthy();
    expect(screen.getByText(/boom/)).toBeTruthy();
  });
});

describe("a database card", () => {
  afterEach(() => vi.useRealTimers());

  it.each([
    ["ok", "Healthy"],
    ["slow", "Slow"],
    ["pool_high", "Connections high"],
    ["down", "Down"],
    ["waiting", "Waiting for the first check"],
  ] as const)("shows the %s status as %s", (status, label) => {
    render(<DatabaseCard db={db({ status })} />);
    expect(screen.getByText(label)).toBeTruthy();
    expect(screen.getByText("PostgreSQL")).toBeTruthy();
  });

  it("shows the response time, the usual time and the connect/query split", () => {
    /* Only Date is faked, and "now" is pinned, so the age shown is exactly 20s however slow the machine is. */
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-10-23T10:00:20Z"));
    render(<DatabaseCard db={db({ last_at: "2026-10-23T10:00:00Z" })} />);
    expect(screen.getByText("62 ms")).toBeTruthy();
    expect(screen.getByText("usually 55 ms")).toBeTruthy();
    expect(screen.getByText("connect 12 ms · query 50 ms")).toBeTruthy();
    expect(screen.getByText(/Checked 20s ago/)).toBeTruthy();
  });

  it("shows 'about N times usual' only when the ratio is 2 or more", () => {
    const { unmount } = render(<DatabaseCard db={db({ ratio: 1.9 })} />);
    expect(screen.queryByText(/times usual/)).toBeNull();
    unmount();
    render(<DatabaseCard db={db({ ratio: 3.2, response_ms: 176, status: "slow" })} />);
    expect(screen.getByText("about 3.2 times usual")).toBeTruthy();
  });

  it("leaves out the usual line when it is not known yet", () => {
    render(<DatabaseCard db={db({ usual_ms: null, ratio: null })} />);
    expect(screen.queryByText(/usually/)).toBeNull();
  });

  it("shows connection use as a bar, amber from 85%", () => {
    const { unmount, container } = render(<DatabaseCard db={db()} />);
    expect(screen.getByText("48 of 100 server sessions (all users) (48%)")).toBeTruthy();
    expect(container.querySelector(".db-bar__fill")?.classList.contains("is-high")).toBe(false);
    unmount();
    const high = render(<DatabaseCard db={db({ sessions_used: 84, sessions_pct: 84 })} />);
    expect(high.container.querySelector(".db-bar__fill")?.classList.contains("is-high")).toBe(false);
    high.unmount();
    const over = render(<DatabaseCard db={db({ status: "pool_high", sessions_used: 85, sessions_pct: 85 })} />);
    expect(over.container.querySelector(".db-bar__fill")?.classList.contains("is-high")).toBe(true);
    expect(screen.getByText("85 of 100 server sessions (all users) (85%)")).toBeTruthy();
  });

  it("labels the bar as the whole server's sessions and adds the app login's own, even when the total is hidden", () => {
    const { unmount } = render(<DatabaseCard db={db({ own_sessions: 3 })} />);
    expect(screen.getByRole("progressbar").getAttribute("aria-label")).toBe("Server sessions (all users)");
    expect(screen.getByTestId("own-sessions").textContent).toBe("app login's own sessions: 3");
    unmount();
    render(<DatabaseCard db={db({ own_sessions: 2, sessions_used: null, sessions_max: null, sessions_pct: null, sessions_note: "grant pg_monitor" })} />);
    expect(screen.queryByRole("progressbar")).toBeNull();
    expect(screen.getByText("grant pg_monitor")).toBeTruthy();
    expect(screen.getByTestId("own-sessions").textContent).toBe("app login's own sessions: 2");
  });

  it("says connection use is not read when the check is not deep", () => {
    render(<DatabaseCard db={db({ deep: false, engine: "Oracle", sessions_used: null, sessions_max: null, sessions_pct: null })} />);
    expect(screen.getByText("Connection use isn't read for Oracle.")).toBeTruthy();
    expect(screen.queryByRole("progressbar")).toBeNull();
  });

  it("shows the note, not the generic line, when connection use can't be read", () => {
    const note = "Connection use can't be read: grant SELECT ON v_$session to the monitoring user.";
    render(<DatabaseCard db={db({ engine: "Oracle", sessions_used: null, sessions_max: null, sessions_pct: null, sessions_note: note })} />);
    expect(screen.getByRole("note").textContent).toBe(note);
    expect(screen.queryByText("Connection use couldn't be read on the last check.")).toBeNull();
  });

  it("shows nothing extra when there is no note", () => {
    render(<DatabaseCard db={db({ sessions_used: null, sessions_max: null, sessions_pct: null })} />);
    expect(screen.queryByRole("note")).toBeNull();
    expect(screen.getByText("Connection use couldn't be read on the last check.")).toBeTruthy();
  });

  it("keeps the muted text for an engine whose connection use is not read", () => {
    render(<DatabaseCard db={db({ deep: false, engine: "Fabric", sessions_used: null, sessions_max: null, sessions_pct: null, sessions_note: null })} />);
    expect(screen.queryByRole("note")).toBeNull();
    expect(screen.getByText("Connection use isn't read for Fabric.")).toBeTruthy();
  });

  it("shows the detail text and a dash when there is no response time", () => {
    render(<DatabaseCard db={db({ status: "down", response_ms: null, detail: "The connection was refused." })} />);
    expect(screen.getByText("The connection was refused.")).toBeTruthy();
    expect(screen.getByText("—")).toBeTruthy();
  });

  it("says it has not checked yet when there is no check time", () => {
    render(<DatabaseCard db={db({ status: "waiting", last_at: null, response_ms: null, series: [] })} />);
    expect(screen.getByText("Not checked yet")).toBeTruthy();
    expect(screen.queryByRole("img")).toBeNull();
  });
});

describe("the sparkline", () => {
  const paths = (c: HTMLElement, cls: string) => [...c.querySelectorAll(`.${cls}`)];

  it("draws one line, labelled for screen readers, with a dashed line at the usual time", () => {
    const { container } = render(<DbSparkline series={[sample(1, 40), sample(2, 80), sample(3, 60)]} usual={55} />);
    expect(paths(container, "db-spark__line")).toHaveLength(1);
    expect(paths(container, "db-spark__usual")).toHaveLength(1);
    expect(screen.getByRole("img").getAttribute("aria-label")).toBe("Response time over the last 3 checks: lowest 40 ms, highest 80 ms, latest 60 ms.");
  });

  it("breaks the line at a check with no reading and marks failed checks", () => {
    const { container } = render(<DbSparkline series={[sample(1, 40), sample(2, 50), sample(3, null, false), sample(4, 60), sample(5, 70)]} usual={null} />);
    expect(paths(container, "db-spark__line")).toHaveLength(2);
    expect(paths(container, "db-spark__area")).toHaveLength(2);
    expect(paths(container, "db-spark__fail")).toHaveLength(1);
    expect(paths(container, "db-spark__usual")).toHaveLength(0);
    expect(screen.getByRole("img").getAttribute("aria-label")).toMatch(/1 failed/);
  });

  it("shows a lone reading as a dot, not a line", () => {
    const { container } = render(<DbSparkline series={[sample(1, 45)]} usual={50} />);
    expect(paths(container, "db-spark__line")).toHaveLength(0);
    expect(paths(container, "db-spark__dot")).toHaveLength(1);
    expect(screen.getByRole("img").getAttribute("aria-label")).toMatch(/last 1 check:/);
  });

  it("copes with a series of only gaps", () => {
    const { container } = render(<DbSparkline series={[sample(1, null, false), sample(2, null, false)]} usual={null} />);
    expect(paths(container, "db-spark__line")).toHaveLength(0);
    expect(paths(container, "db-spark__dot")).toHaveLength(0);
    expect(screen.getByRole("img").getAttribute("aria-label")).toMatch(/No response time was recorded/);
    expect(container.innerHTML).not.toMatch(/NaN/);
  });

  it("draws nothing for an empty series", () => {
    const { container } = render(<DbSparkline series={[]} usual={55} />);
    expect(container.innerHTML).toBe("");
  });
});
