import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { CodeRepositoryInfo } from "../api/settings";
import type { Environment, Product } from "../api/types";

const fetchRepository = vi.fn();
const saveRepository = vi.fn();
const saveRepositoryEnvironment = vi.fn();
const registerRepositoryEnvironment = vi.fn();
const removeRepository = vi.fn();
const testRepository = vi.fn();
vi.mock("../api/settings", async (original) => ({
  ...(await original<typeof import("../api/settings")>()),
  fetchRepository: (...a: unknown[]) => fetchRepository(...a),
  saveRepository: (...a: unknown[]) => saveRepository(...a),
  saveRepositoryEnvironment: (...a: unknown[]) => saveRepositoryEnvironment(...a),
  registerRepositoryEnvironment: (...a: unknown[]) => registerRepositoryEnvironment(...a),
  removeRepository: (...a: unknown[]) => removeRepository(...a),
  testRepository: (...a: unknown[]) => testRepository(...a),
}));

let admin = true;
vi.mock("../session", () => ({
  useSession: () => ({ can: { admin }, withFreshSignIn: <T,>(action: () => Promise<T>) => action() }),
}));
const ask = vi.fn();
const toast = vi.fn();
vi.mock("../ui/overlays", () => ({ useOverlays: () => ({ ask: (...a: unknown[]) => ask(...a), toast: (...a: unknown[]) => toast(...a) }) }));

import { CodeRepositorySection, codeRepositoryPath } from "./CodeRepository";

const P = { key: "RITESYNC", name: "RiteSync", environments: [] } as unknown as Product;
const E = { key: "DEV", display_order: 1, mode: "shadow" } as unknown as Environment;

const env = (changes: object = {}) => ({
  environment: "DEV",
  configured: false,
  enabled: false,
  base_branch: null,
  app_url: null,
  version_url: null,
  allow_writes: false,
  registered: false,
  registered_at: null,
  sdlc_message: null,
  updated_by: null,
  updated_at: null,
  ...changes,
});
const info = (changes: Partial<CodeRepositoryInfo> = {}): CodeRepositoryInfo => ({
  product: "RITESYNC",
  configured: false,
  source: null,
  provider: null,
  owner: null,
  name: null,
  host_url: null,
  updated_by: null,
  updated_at: null,
  environments: [env()],
  ...changes,
});
const saved = (envChanges: object = {}) =>
  info({
    configured: true,
    source: "app",
    provider: "gitlab",
    owner: "rite/platform",
    name: "ritesync",
    host_url: "https://gitlab.example.com",
    environments: [env({ configured: true, enabled: true, base_branch: "develop", app_url: "https://dev.example.com", ...envChanges })],
  });

const mount = () =>
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter>
        <CodeRepositorySection p={P} e={E} />
      </MemoryRouter>
    </QueryClientProvider>,
  );

const type = (label: string, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } });

beforeEach(() => {
  admin = true;
  for (const m of [fetchRepository, saveRepository, saveRepositoryEnvironment, registerRepositoryEnvironment, removeRepository, testRepository, ask, toast]) m.mockReset();
  ask.mockResolvedValue("Because");
});

describe("the Code repository section", () => {
  it("fills in a new repository and saves it, then the environment, and says it is registered", async () => {
    fetchRepository.mockResolvedValue(info());
    saveRepository.mockResolvedValue(saved({ registered: false }));
    saveRepositoryEnvironment.mockResolvedValue(saved({ registered: true }));
    mount();
    await screen.findByLabelText("Code host");
    expect((screen.getByLabelText("Base branch") as HTMLInputElement).value).toBe("develop");
    fireEvent.change(screen.getByLabelText("Code host"), { target: { value: "gitlab" } });
    expect(screen.getByText(/subgroups separated by a slash/)).toBeTruthy();
    type("Owner", "rite/platform");
    type("Repository name", "ritesync");
    type("GitLab address", "https://gitlab.example.com");
    type("App address", "https://dev.example.com");
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(saveRepositoryEnvironment).toHaveBeenCalled());
    expect(saveRepository).toHaveBeenCalledWith(
      "RITESYNC",
      { provider: "gitlab", owner: "rite/platform", name: "ritesync", host_url: "https://gitlab.example.com" },
      "Because",
    );
    expect(saveRepositoryEnvironment).toHaveBeenCalledWith(
      "RITESYNC",
      "DEV",
      { enabled: true, base_branch: "develop", app_url: "https://dev.example.com", version_url: null, allow_writes: false },
      "Because",
    );
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Saved and registered with the SDLC service.", "ok"));
  });

  it("keeps the setting when the SDLC service can't be reached and offers Retry", async () => {
    fetchRepository.mockResolvedValue(saved());
    saveRepositoryEnvironment.mockResolvedValue(saved({ registered: false, sdlc_message: "The SDLC Service could not be reached (ConnectError)" }));
    registerRepositoryEnvironment.mockResolvedValue(saved({ registered: true }));
    mount();
    await screen.findByText("Saved, not yet registered with SDLC");
    await screen.findByDisplayValue("rite/platform"); // Save is off until the form has the saved values
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith(expect.stringContaining("not yet registered"), "warn"));
    expect(screen.getByText(/The SDLC Service could not be reached/)).toBeTruthy();
    expect(saveRepository).not.toHaveBeenCalled(); // the repository itself did not change
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(registerRepositoryEnvironment).toHaveBeenCalledWith("RITESYNC", "DEV"));
    await screen.findByText("Registered with SDLC");
  });

  it("tests the values typed and shows each check in plain words", async () => {
    fetchRepository.mockResolvedValue(info());
    testRepository.mockResolvedValue([
      { name: "Access", ok: true, detail: "The app is installed", latency_ms: 0 },
      { name: "Base branch", ok: false, detail: "develop does not exist", latency_ms: 0 },
    ]);
    mount();
    await screen.findByLabelText("Owner");
    type("Owner", "rite-digital");
    type("Repository name", "ritesync");
    fireEvent.click(screen.getByRole("button", { name: "Test" }));
    await screen.findByText(/develop does not exist/);
    expect(testRepository).toHaveBeenCalledWith("RITESYNC", { provider: "github", owner: "rite-digital", name: "ritesync", host_url: null }, "develop");
    expect(screen.getByText("Failed")).toBeTruthy();
  });

  it("removes the repository after asking", async () => {
    fetchRepository.mockResolvedValue(saved());
    removeRepository.mockResolvedValue(info());
    mount();
    await screen.findByLabelText("Owner");
    fireEvent.click(screen.getByRole("button", { name: "Remove" }));
    await waitFor(() => expect(removeRepository).toHaveBeenCalledWith("RITESYNC", "Because"));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Code repository of RiteSync removed.", "ok"));
  });

  it("shows the server's SDLC_REPOSITORIES setting as such, and Remove is off", async () => {
    fetchRepository.mockResolvedValue(info({ configured: true, source: "env", provider: "github", owner: "rite", name: "ritesync" }));
    mount();
    await screen.findByText(/Using the server's setting \(rite\/ritesync on GitHub/);
    expect((screen.getByRole("button", { name: "Remove" }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("saves nothing when the reason is cancelled", async () => {
    fetchRepository.mockResolvedValue(saved());
    ask.mockResolvedValue(null);
    mount();
    // The saved values reach the form one render after the query; Save is off until then.
    await screen.findByDisplayValue("rite/platform");
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(ask).toHaveBeenCalled());
    expect(saveRepositoryEnvironment).not.toHaveBeenCalled();
  });

  it("is read-only for anyone but an Admin", async () => {
    admin = false;
    fetchRepository.mockResolvedValue(saved());
    mount();
    await screen.findByText("rite/platform/ritesync");
    expect(screen.getByText("Code fixes go to branch develop")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
    expect(screen.queryByLabelText("Owner")).toBeNull();
  });

  it("links an incident's refused code fix to the section", () => {
    expect(codeRepositoryPath("RITESYNC", "PROD")).toBe("/apps/RITESYNC/PROD#code-repository");
  });
});
