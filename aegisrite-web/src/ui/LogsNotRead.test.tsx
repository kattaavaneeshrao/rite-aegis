import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

const fetchMap = vi.fn();
const fetchLogMapping = vi.fn();
let admin = true;

vi.mock("../api/maps", async (original) => ({ ...(await original<typeof import("../api/maps")>()), fetchMap: (...a: unknown[]) => fetchMap(...a) }));
vi.mock("../api/catalog", async (original) => ({ ...(await original<typeof import("../api/catalog")>()), fetchLogMapping: (...a: unknown[]) => fetchLogMapping(...a) }));
vi.mock("../session", () => ({ useSession: () => ({ can: { admin } }) }));

import { LogsNotReadBanner, LogsNotReadEmpty, setUpLogReadingTo } from "./LogsNotRead";

const withLoki = { readiness: [{ need: "log", label: "Logs", without: "", given_by: ["Loki"] }] };
const noLoki = { readiness: [{ need: "log", label: "Logs", without: "", given_by: [] }] };
const mapping = (body: unknown) => ({ product: "PROBEAPP", body, revision: body ? 1 : null, updated_by: null, updated_at: null });

function show(ui: React.ReactElement) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>{ui}</MemoryRouter>
    </QueryClientProvider>,
  );
}
const banner = () => <LogsNotReadBanner product="PROBEAPP" productName="ProbeApp" env="DEV" />;

beforeEach(() => {
  fetchMap.mockReset();
  fetchLogMapping.mockReset();
  admin = true;
});

describe("the logs-not-read signpost", () => {
  it("tells an Admin that Loki is connected but not read, and links to the suggestion for this environment", async () => {
    fetchMap.mockResolvedValue(withLoki);
    fetchLogMapping.mockResolvedValue(mapping(null));
    show(banner());
    expect((await screen.findByTestId("logs-not-read")).textContent).toContain("Loki is connected, but Aegis isn't reading ProbeApp's logs yet.");
    expect(screen.getByRole("link", { name: /Set up log reading/ }).getAttribute("href")).toBe(setUpLogReadingTo("DEV"));
    expect(setUpLogReadingTo("DEV")).toBe("/catalog/log-mapping?suggest=DEV");
  });

  it("tells others an Admin sets it up, with no link", async () => {
    admin = false;
    fetchMap.mockResolvedValue(withLoki);
    fetchLogMapping.mockResolvedValue(mapping(null));
    show(banner());
    expect((await screen.findByTestId("logs-not-read")).textContent).toContain("An Admin sets it up under Catalog, Log mapping.");
    expect(screen.queryByRole("link")).toBeNull();
  });

  it("says nothing once a mapping is saved", async () => {
    fetchMap.mockResolvedValue(withLoki);
    fetchLogMapping.mockResolvedValue(mapping({ fields: {} }));
    show(banner());
    await vi.waitFor(() => expect(fetchLogMapping).toHaveBeenCalled());
    await new Promise((r) => setTimeout(r, 20));
    expect(screen.queryByTestId("logs-not-read")).toBeNull();
  });

  it("says nothing, and doesn't ask for the mapping, when the map has no log source", async () => {
    fetchMap.mockResolvedValue(noLoki);
    show(banner());
    await vi.waitFor(() => expect(fetchMap).toHaveBeenCalled());
    await new Promise((r) => setTimeout(r, 20));
    expect(screen.queryByTestId("logs-not-read")).toBeNull();
    expect(fetchLogMapping).not.toHaveBeenCalled();
  });

  it("gives the log tabs an empty state with the same step", () => {
    show(<LogsNotReadEmpty productName="ProbeApp" env="DEV" />);
    expect(screen.getByText("Aegis isn't reading ProbeApp's logs yet.")).toBeTruthy();
    expect(screen.getByRole("link", { name: "Set up log reading" }).getAttribute("href")).toBe("/catalog/log-mapping?suggest=DEV");
  });
});
