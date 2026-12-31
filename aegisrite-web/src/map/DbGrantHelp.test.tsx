import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

const toast = vi.fn();
vi.mock("../ui/overlays", () => ({ useOverlays: () => ({ ask: vi.fn(), toast }) }));

import { DbGrantHelp } from "./DbGrantHelp";
import { dbGrant } from "./dbGrants";

afterEach(() => {
  toast.mockReset();
  vi.unstubAllGlobals();
});

describe("the grant help in a database box", () => {
  it.each(["PostgreSQL", "Oracle", "MySQL", "SQL Server"])("shows the %s statements", (engine) => {
    render(<DbGrantHelp type="database" engine={engine} />);
    expect(screen.getByText("Create the read-only monitoring user")).toBeTruthy();
    expect(screen.getByLabelText(`${dbGrant(engine)!.engine} statements`).textContent).toBe(dbGrant(engine)!.sql);
  });

  it("says nothing is to be granted for Fabric, with no copy button", () => {
    render(<DbGrantHelp type="database" engine="Fabric" />);
    expect(screen.getByText(/only the port is checked for Fabric/i)).toBeTruthy();
    expect(screen.queryByRole("button", { name: /copy/i })).toBeNull();
  });

  it("copies the exact statements and says so", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal("navigator", { clipboard: { writeText } });
    render(<DbGrantHelp type="database" engine="Oracle" />);
    fireEvent.click(screen.getByRole("button", { name: /copy/i }));
    expect(writeText).toHaveBeenCalledWith(dbGrant("Oracle")!.sql);
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Statements copied.", "ok"));
  });

  it("warns when the clipboard is refused", async () => {
    vi.stubGlobal("navigator", { clipboard: { writeText: vi.fn().mockRejectedValue(new Error("no")) } });
    render(<DbGrantHelp type="database" engine="MySQL" />);
    fireEvent.click(screen.getByRole("button", { name: /copy/i }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith(expect.stringContaining("Couldn't copy"), "warn"));
  });

  it("is hidden for other box types and before an engine is chosen", () => {
    const a = render(<DbGrantHelp type="app" engine="Oracle" />);
    expect(a.container.innerHTML).toBe("");
    const b = render(<DbGrantHelp type="database" engine="" />);
    expect(b.container.innerHTML).toBe("");
  });
});
