import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { Product } from "../api/types";

let products: Product[] = [];
vi.mock("../api/queries", () => ({ useProducts: () => ({ data: products, isLoading: false, error: null }) }));
vi.mock("../session", () => ({
  useSession: () => ({ user: { name: "Ada Admin", roles: ["Admin"] }, can: { admin: true, stop: true, approve: true } }),
}));
vi.mock("../ui/overlays", () => ({ useOverlays: () => ({ toast: () => undefined }) }));
vi.mock("./useKill", () => ({ useKill: () => ({ kill: { isLoading: false, isError: false }, on: false, toggle: () => undefined }) }));
vi.mock("../search/CommandBar", () => ({ SearchTrigger: () => null }));

import { ConsoleProvider } from "../console";
import { Topbar } from "./Topbar";

const EMPTY: Product = { id: "1", key: "EQUIPRITE", name: "EquipRite", environments: [] };
const READY: Product = { id: "2", key: "RITESYNC", name: "RiteSync", environments: [{ key: "PROD", display_order: 0, mode: "shadow" }] };

const show = () =>
  render(
    <MemoryRouter>
      <ConsoleProvider>
        <Topbar />
      </ConsoleProvider>
    </MemoryRouter>,
  );

beforeEach(() => window.localStorage.clear());

describe("an application with no environment yet", () => {
  it("is not opened first when another application has one", () => {
    products = [EMPTY, READY];
    show();
    expect(screen.getByText("RiteSync")).toBeTruthy();
    expect(screen.getByText("PROD · Observe")).toBeTruthy();
  });

  it("still shows the switcher, so the other applications stay reachable", () => {
    products = [EMPTY, READY];
    window.localStorage.setItem("aegis.scope", JSON.stringify({ product: "EQUIPRITE" }));
    show();
    expect(screen.queryByText("No application registered yet")).toBeNull();
    expect(screen.getByText("No environment yet")).toBeTruthy();

    fireEvent.click(screen.getByText("EquipRite"));
    expect(screen.getByText(/None yet\./)).toBeTruthy();
    expect(screen.queryByText(/^Set up/)).toBeNull();
    fireEvent.click(screen.getByText("RiteSync"));
    expect(screen.getByText("PROD · Observe")).toBeTruthy();
  });

  it("opens even when it is the only application", () => {
    products = [EMPTY];
    show();
    expect(screen.getByText("EquipRite")).toBeTruthy();
    expect(screen.getByText("No environment yet")).toBeTruthy();
  });

  it("says no application is registered only when there is none", () => {
    products = [];
    show();
    expect(screen.getByText("No application registered yet")).toBeTruthy();
  });
});
