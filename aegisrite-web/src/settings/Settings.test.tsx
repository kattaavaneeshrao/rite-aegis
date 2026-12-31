import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { AppSettings, Readiness } from "../api/settings";

const api = vi.fn();
const put = vi.fn();
const post = vi.fn();
const goTo = vi.fn();
const ask = vi.fn();
const toast = vi.fn();
let can = { admin: true, stop: true };

vi.mock("../api/client", async (original) => ({
  ...(await original<typeof import("../api/client")>()),
  api: (...a: unknown[]) => api(...a),
  put: (...a: unknown[]) => put(...a),
  post: (...a: unknown[]) => post(...a),
}));
vi.mock("../console", () => {
  const product = { key: "RITESYNC", name: "RiteSync", environments: [{ key: "PROD" }, { key: "DEV" }] };
  return {
    useScope: () => ({ products: [product], product, env: product.environments[0], setProduct: vi.fn(), setEnv: vi.fn(), goTo }),
  };
});
vi.mock("../session", () => ({
  useSession: () => ({ can, config: { methods: ["password"] }, withFreshSignIn: (f: () => unknown) => f() }),
}));
vi.mock("../ui/overlays", () => ({ useOverlays: () => ({ ask, toast }) }));
vi.mock("../pages/Agents", () => ({ ModelsTab: () => <div>Models tab body</div> }));
vi.mock("../pages/People", () => ({ People: () => <div>People page body</div> }));

import { expectAccessible } from "../test/a11y";
import { Settings } from "../pages/Settings";
import { AddApp } from "./AddApp";
import { guideFor } from "./checklistLinks";
import { AppSettingsSection } from "./AppSettingsSection";

const settings: AppSettings = {
  product: "RITESYNC",
  environments: ["PROD", "DEV"],
  settings: [
    { key: "silence_seconds", label: "Silence timeout", unit: "seconds", help: "h", low: 1, high: 600000, default: 300, product_value: null, environment_values: {} },
    { key: "probe_failures_before_incident", label: "Probe failures before a ticket", unit: "failures", help: "h", low: 1, high: 1000, default: 3, product_value: 5, environment_values: { DEV: 2 } },
  ],
};

const emailSettings = {
  source: "environment",
  enabled: false,
  configured: false,
  host: "",
  port: 587,
  security: "STARTTLS",
  username: "",
  sender: "",
  password_set: false,
  password_hint: "",
  recipients: [],
  include_involved: true,
  min_priority: "High",
  events: [{ kind: "opened", label: "Incident opened", enabled: true }],
  updated_by: null,
  updated_at: null,
};

const readiness: Readiness = {
  product: "RITESYNC",
  environment: "PROD",
  ready: false,
  steps: [
    { key: "product", label: "Application registered", status: "done", detail: "RiteSync (RITESYNC)", fix: "apps", testable: false },
    { key: "loki", label: "Loki connected and reachable", status: "failing", detail: "401 from Loki", fix: "map", testable: true },
    { key: "log_mapping", label: "Log mapping present", status: "missing", detail: "No log mapping yet", fix: "log_mapping", testable: false },
  ],
};

function Where() {
  return <div data-testid="where">{useLocation().pathname}</div>;
}

function mount(path: string, ui: React.ReactNode = <Settings />) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="/settings" element={ui} />
          <Route path="/settings/:section" element={ui} />
          <Route path="*" element={<Where />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  [api, put, post, goTo, ask, toast].forEach((m) => m.mockReset());
  can = { admin: true, stop: true };
  api.mockImplementation((url: string) => {
    if (url.includes("/readiness")) return Promise.resolve(readiness);
    if (url.startsWith("/api/v1/settings/apps/")) return Promise.resolve(settings);
    if (url.includes("/notifications/deliveries")) return Promise.resolve([]);
    if (url.includes("/settings/notifications/email")) return Promise.resolve(emailSettings);
    return Promise.reject(new Error(`unexpected ${url}`));
  });
});

describe("Settings", () => {
  it("opens on Models and lists every section", async () => {
    mount("/settings");
    expect(await screen.findByText("Models tab body")).toBeTruthy();
    const tabs = within(screen.getByRole("tablist"));
    for (const name of ["Models", "Notifications", "Apps", "People & roles", "Integrations"]) expect(tabs.getByRole("tab", { name })).toBeTruthy();
  });

  it("shows the existing People page as a section", async () => {
    mount("/settings/people");
    expect(await screen.findByText("People page body")).toBeTruthy();
  });

  it("an unknown section goes to Models", async () => {
    mount("/settings/nothing");
    expect(await screen.findByText("Models tab body")).toBeTruthy();
  });

  it("links the existing integration pages", async () => {
    mount("/settings/integrations");
    expect((await screen.findByRole("link", { name: "Open" }, { timeout: 2000 }).catch(() => null)) ?? screen.getAllByRole("link", { name: "Open" })[0]).toBeTruthy();
    expect(screen.getByText("Log mapping")).toBeTruthy();
    expect(screen.getByText("Knowledge")).toBeTruthy();
  });

  it("shows the notification channel and a test for it", async () => {
    api.mockImplementation((url: string) =>
      url.includes("/readiness")
        ? Promise.resolve({ ...readiness, steps: [{ key: "notifications", label: "Notifications channel set", status: "missing", detail: "No Teams or Email box", fix: "map", testable: true }] })
        : Promise.resolve(url.includes("/settings/notifications/email") ? emailSettings : []),
    );
    mount("/settings/notifications");
    expect(await screen.findByText("Notifications channel set")).toBeTruthy();
    expect(screen.getByText("Nothing sent yet.")).toBeTruthy();
    expect(await screen.findByRole("heading", { name: "Email" })).toBeTruthy();
  });

  it("is for Admins, except Models", async () => {
    can = { admin: false, stop: true };
    mount("/settings/apps");
    expect(await screen.findByText("Settings are for Admins.")).toBeTruthy();
  });
});

describe("Apps section", () => {
  it("shows the default until overridden, and the product value where there is one", async () => {
    mount("/settings/apps", <AppSettingsSection />);
    const row = (await screen.findByText("Silence timeout")).closest("tr") as HTMLElement;
    expect(within(row).getByText("Default")).toBeTruthy();
    expect(within(row).getAllByText("300 seconds").length).toBe(2);
    const probes = screen.getByText("Probe failures before a ticket").closest("tr") as HTMLElement;
    expect(within(probes).getByText("Application")).toBeTruthy();
    expect(within(probes).getByText("5 failures")).toBeTruthy();
  });

  it("an environment's own value shows when that environment is chosen", async () => {
    mount("/settings/apps", <AppSettingsSection />);
    await screen.findByText("Silence timeout");
    fireEvent.change(screen.getByLabelText("RiteSync environment"), { target: { value: "DEV" } });
    const probes = screen.getByText("Probe failures before a ticket").closest("tr") as HTMLElement;
    expect(within(probes).getByText("This environment")).toBeTruthy();
    expect(within(probes).getByText("2 failures")).toBeTruthy();
  });

  it("saves an override with a reason, for the chosen environment", async () => {
    ask.mockResolvedValue("Batch product, quiet at night");
    put.mockResolvedValue({ ...settings, settings: [{ ...settings.settings[0], environment_values: { DEV: 900 } }, settings.settings[1]] });
    mount("/settings/apps", <AppSettingsSection />);
    await screen.findByText("Silence timeout");
    fireEvent.change(screen.getByLabelText("RiteSync environment"), { target: { value: "DEV" } });
    fireEvent.change(screen.getByLabelText("Silence timeout for RiteSync DEV"), { target: { value: "900" } });
    const row = screen.getByText("Silence timeout").closest("tr") as HTMLElement;
    fireEvent.click(within(row).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(put).toHaveBeenCalled());
    expect(put).toHaveBeenCalledWith("/api/v1/settings/apps/RITESYNC/silence_seconds", { value: 900, environment: "DEV", reason: "Batch product, quiet at night" });
  });

  it("refuses a value outside the range", async () => {
    mount("/settings/apps", <AppSettingsSection />);
    await screen.findByText("Silence timeout");
    fireEvent.change(screen.getByLabelText("Probe failures before a ticket for RiteSync"), { target: { value: "5000" } });
    const row = screen.getByText("Probe failures before a ticket").closest("tr") as HTMLElement;
    expect((within(row).getByRole("button", { name: "Save" }) as HTMLButtonElement).disabled).toBe(true);
    expect(within(row).getByText("1 to 1000 failures")).toBeTruthy();
  });
});

describe("Add an app checklist", () => {
  it("shows each step's status and a fix for those not done", async () => {
    mount("/settings/add-app", <AddApp />);
    expect(await screen.findByText("Loki connected and reachable")).toBeTruthy();
    expect(screen.getByText(/1 of 3 done/)).toBeTruthy();
    expect(screen.getByText("401 from Loki")).toBeTruthy();
    const loki = document.querySelector('[data-step="loki"]') as HTMLElement;
    expect(within(loki).getByText("Failing")).toBeTruthy();
    expect(within(loki).getByRole("button", { name: "Test" })).toBeTruthy();
    const product = document.querySelector('[data-step="product"]') as HTMLElement;
    expect(within(product).queryByRole("button", { name: "Fix" })).toBeNull();
    expect(within(product).getByRole("button", { name: "Open" })).toBeTruthy();
    expect(within(product).getByText(/Found: RiteSync/)).toBeTruthy();
    expect(within(product).queryByRole("button", { name: "Test" })).toBeNull();
  });

  it("Test runs the step's check and shows each result", async () => {
    post.mockResolvedValue([{ name: "Loki", ok: false, detail: "Refused", latency_ms: 12 }]);
    mount("/settings/add-app", <AddApp />);
    await screen.findByText("Loki connected and reachable");
    const loki = document.querySelector('[data-step="loki"]') as HTMLElement;
    fireEvent.click(within(loki).getByRole("button", { name: "Test" }));
    expect(await within(loki).findByText(/Refused/)).toBeTruthy();
    expect(post).toHaveBeenCalledWith("/api/v1/settings/apps/RITESYNC/PROD/readiness/loki:test");
  });

  it("Fix goes to where the step is fixed", async () => {
    mount("/settings/add-app", <AddApp />);
    await screen.findByText("Loki connected and reachable");
    fireEvent.click(within(document.querySelector('[data-step="log_mapping"]') as HTMLElement).getByRole("button", { name: "Set up" }));
    await waitFor(() => expect(screen.getByTestId("where").textContent).toBe("/catalog/log-mapping"));
    expect(goTo).toHaveBeenCalledWith("RITESYNC", "PROD");
  });

  it("the map fix selects the environment first", async () => {
    mount("/settings/add-app", <AddApp />);
    await screen.findByText("Loki connected and reachable");
    fireEvent.click(within(document.querySelector('[data-step="loki"]') as HTMLElement).getByRole("button", { name: "Fix" }));
    await waitFor(() => expect(goTo).toHaveBeenCalledWith("RITESYNC", "PROD"));
    expect(screen.getByTestId("where").textContent).toBe("/map");
  });

  it("marks only the first unfinished step as the next step, with why it matters", async () => {
    mount("/settings/add-app", <AddApp />);
    await screen.findByText("Loki connected and reachable");
    const marked = document.querySelectorAll("[data-next]");
    expect(marked.length).toBe(1);
    expect((marked[0] as HTMLElement).dataset.step).toBe("loki");
    expect(within(marked[0] as HTMLElement).getByText("Next step")).toBeTruthy();
    expect(within(marked[0] as HTMLElement).getByText(/Why it matters: .*no logs to read/)).toBeTruthy();
  });

  it("each step links to its place, scoped to the environment where the page reads it", () => {
    const step = (key: string, status: "done" | "missing" | "failing", detail = "") => ({ key, label: key, status, detail, fix: "map", testable: false });
    expect(guideFor(step("loki", "failing"), "RITESYNC").main).toEqual({ label: "Fix", to: "/map?select=loki", scoped: true });
    expect(guideFor(step("database", "missing"), "RITESYNC").main.to).toBe("/map?select=database");
    expect(guideFor(step("notifications", "missing"), "RITESYNC").main).toEqual({ label: "Set up", to: "/map?select=teams", scoped: true });
    expect(guideFor(step("components", "done"), "RITESYNC").more[0]?.to).toBe("/health/services");
    expect(guideFor(step("product", "done"), "RITESYNC").main).toEqual({ label: "Open", to: "/apps#app-RITESYNC", scoped: false });
    expect(guideFor(step("sdlc", "missing", "No code repository is set"), "RITESYNC", "PROD").main).toEqual({
      label: "Set up",
      to: "/apps/RITESYNC/PROD#code-repository",
      scoped: false,
    });
    expect(guideFor(step("sdlc", "missing", "no app URL yet"), "RITESYNC", "PROD").more[0]?.to).toBe("/map?select=app");
  });

  it("sends the SDLC step to the environment's Code repository section; the env setting is only a footnote", async () => {
    const sdlc = { key: "sdlc", label: "SDLC", status: "missing" as const, detail: "No code repository is set for RITESYNC PROD", fix: "sdlc", testable: true };
    api.mockImplementation(() => Promise.resolve({ ...readiness, steps: [sdlc] }));
    mount("/settings/add-app", <AddApp />);
    await screen.findByText(/Why it matters/);
    expect(screen.queryByRole("button", { name: "Copy" })).toBeNull();
    expect(screen.getByText(/Without a setting here the server's SDLC_REPOSITORIES/)).toBeTruthy();
    fireEvent.click(within(document.querySelector('[data-step="sdlc"]') as HTMLElement).getByRole("button", { name: "Set up" }));
    await waitFor(() => expect(screen.getByTestId("where").textContent).toContain("/apps/RITESYNC/PROD"));
    expect(guideFor({ ...sdlc, status: "done" }, "RITESYNC", "PROD").command).toBeNull();
  });

  it("still shows the command for the SDLC service address when the service is not set up", () => {
    const sdlc = { key: "sdlc", label: "SDLC", status: "missing" as const, detail: "Not set up: the SDLC service is not configured.", fix: "sdlc", testable: true };
    expect(guideFor(sdlc, "RITESYNC", "PROD").command?.text).toMatch(/^SDLC_SERVICE_URL=/);
  });
});

describe("Settings accessibility", () => {
  it("has a labelled tablist, named controls and a selected tab", async () => {
    const { container } = mount("/settings/apps");
    await screen.findByRole("tablist");
    await waitFor(() => expect(container.querySelector("select, input, button")).toBeTruthy());
    expect(within(screen.getByRole("tablist")).getAllByRole("tab").filter((t) => t.getAttribute("aria-selected") === "true").length).toBe(1);
    expectAccessible(container);
  });
});
