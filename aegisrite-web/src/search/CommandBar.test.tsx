import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

const fetchSearch = vi.fn();
const fetchIncidentApprovals = vi.fn();
const goTo = vi.fn();
const setProduct = vi.fn();
let canApprove = true;

vi.mock("../api/incidents", () => ({ fetchIncidentApprovals: (...a: unknown[]) => fetchIncidentApprovals(...a) }));
vi.mock("../console", () => ({
  useScope: () => ({ products: [{ key: "RITESYNC", name: "RiteSync", environments: [{ key: "LOCAL_STACK" }] }], goTo, setProduct }),
}));
vi.mock("../session", () => ({ useSession: () => ({ can: { approve: canApprove } }) }));
vi.mock("./model", async (original) => ({
  ...(await original<typeof import("./model")>()),
  fetchSearch: (...a: unknown[]) => fetchSearch(...a),
}));

import { CommandBar, SearchTrigger } from "./CommandBar";

function Where() {
  const l = useLocation();
  return <div data-testid="where">{l.pathname + l.search}</div>;
}

function mount(path = "/dashboard") {
  return render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={[path]}>
        <SearchTrigger />
        <CommandBar />
        <Routes>
          <Route path="*" element={<Where />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const hits = [
  { kind: "incident", id: "i1", title: "INC-F01-1  Loader stalled", subtitle: "RITESYNC LOCAL_STACK", product: "RITESYNC", environment: "LOCAL_STACK", component_id: null, incident_id: null, score: 100 },
  { kind: "person", id: "a@x.test", title: "Ann", subtitle: "a@x.test", product: null, environment: null, component_id: null, incident_id: null, score: 80 },
];

beforeEach(() => {
  fetchSearch.mockReset();
  fetchIncidentApprovals.mockReset();
  fetchIncidentApprovals.mockResolvedValue([]);
  goTo.mockReset();
  setProduct.mockReset();
  window.localStorage.clear();
  canApprove = true;
});

const openBar = () => fireEvent.keyDown(window, { key: "k", ctrlKey: true });
const type = (text: string) => fireEvent.change(screen.getByRole("combobox"), { target: { value: text } });
const key = (k: string) => fireEvent.keyDown(screen.getByRole("combobox"), { key: k });
const options = () => screen.findAllByRole("option", {}, { timeout: 3000 });

describe("the command bar", () => {
  it("opens with Ctrl+K, is a labelled combobox over a listbox, and closes with Escape", () => {
    mount();
    expect(screen.queryByRole("dialog")).toBeNull();
    openBar();
    expect(screen.getByRole("dialog", { name: "Search and commands" })).toBeTruthy();
    const box = screen.getByRole("combobox");
    expect(document.activeElement).toBe(box);
    expect(box.getAttribute("aria-controls")).toBe(screen.getByRole("listbox").id);
    key("Escape");
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("opens from the header's search box and gives focus back when it closes", () => {
    mount();
    const trigger = screen.getByRole("button", { name: "Search Aegis" });
    trigger.focus();
    fireEvent.click(trigger);
    expect(screen.getByRole("dialog")).toBeTruthy();
    key("Escape");
    expect(document.activeElement).toBe(trigger);
  });

  it("keeps Tab inside the dialog", () => {
    mount();
    openBar();
    const box = screen.getByRole("combobox");
    expect(fireEvent.keyDown(box, { key: "Tab" })).toBe(false); // default prevented
    expect(document.activeElement).toBe(box);
  });

  it("shows grouped results and opens the chosen one with the arrows and Enter", async () => {
    fetchSearch.mockResolvedValue(hits);
    mount();
    openBar();
    type("stalled");
    const found = await options();
    expect(found.map((o) => o.textContent)).toEqual(["INC-F01-1  Loader stalledRITESYNC LOCAL_STACK", "Anna@x.test"]);
    expect(screen.getByRole("group", { name: "Incidents" })).toBeTruthy();
    expect(screen.getByRole("group", { name: "People" })).toBeTruthy();
    expect(found[0]?.getAttribute("aria-selected")).toBe("true");
    expect(screen.getByRole("combobox").getAttribute("aria-activedescendant")).toBe(found[0]?.id);
    key("ArrowDown");
    expect(screen.getAllByRole("option")[1]?.getAttribute("aria-selected")).toBe("true");
    key("ArrowUp");
    key("Enter");
    expect(screen.getByTestId("where").textContent).toBe("/incident/i1");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(fetchSearch).toHaveBeenCalledWith("stalled");
  });

  it("remembers what was opened and lists it as recent next time", async () => {
    fetchSearch.mockResolvedValue(hits);
    mount();
    openBar();
    type("stalled");
    fireEvent.click((await options())[0]!);
    openBar();
    expect(screen.getByRole("group", { name: "Recent" })).toBeTruthy();
    expect(screen.getAllByRole("option")[0]?.textContent).toContain("INC-F01-1");
  });

  it("runs 'open System Map for <app> <env>': switches to it and goes to the map", () => {
    mount();
    openBar();
    type("open system map for ritesync local");
    key("Enter");
    expect(goTo).toHaveBeenCalledWith("RITESYNC", "LOCAL_STACK");
    expect(screen.getByTestId("where").textContent).toBe("/map");
  });

  it("offers Approve on an incident with a pending approval, and only then", async () => {
    fetchIncidentApprovals.mockResolvedValue([{ state: "pending" }]);
    const view = mount("/incident/abc");
    openBar();
    type("appr");
    await waitFor(() => expect(screen.getByRole("option", { name: /Approve/ })).toBeTruthy());
    key("Enter");
    expect(screen.getByTestId("where").textContent).toBe("/incident/abc");
    view.unmount();

    fetchIncidentApprovals.mockReset();
    fetchIncidentApprovals.mockResolvedValue([{ state: "approved" }]);
    mount("/incident/abc");
    openBar();
    type("appr");
    await waitFor(() => expect(fetchIncidentApprovals).toHaveBeenCalled());
    await new Promise((r) => setTimeout(r, 50));
    expect(screen.queryByRole("option", { name: /Approve/ })).toBeNull();
  });

  it("says so when nothing is found", async () => {
    fetchSearch.mockResolvedValue([]);
    mount();
    openBar();
    type("zzzz");
    expect(await screen.findByText("Nothing found.", {}, { timeout: 3000 })).toBeTruthy();
  });
});
