import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";
import { NoApplicationsNotice } from "./NoApplicationsNotice";

const show = (admin: boolean, formBelow: boolean) =>
  render(
    <MemoryRouter>
      <NoApplicationsNotice admin={admin} formBelow={formBelow} />
    </MemoryRouter>,
  );

describe("the warning while no application is registered", () => {
  it("tells an Admin to register one below when the form is on the page", () => {
    show(true, true);
    const alert = screen.getByRole("alert");
    expect(alert.textContent).toContain("There are no applications registered.");
    expect(alert.textContent).toContain("Register one below to proceed");
    expect(screen.queryByRole("link")).toBeNull();
  });

  it("links an Admin to Applications & Environments from a page without the form", () => {
    show(true, false);
    const link = screen.getByRole("link", { name: "Open Applications & Environments" });
    expect(link.getAttribute("href")).toBe("/apps");
  });

  it("tells everyone else to ask an Admin", () => {
    show(false, true);
    const alert = screen.getByRole("alert");
    expect(alert.textContent).toContain("There are no applications registered.");
    expect(alert.textContent).toContain("Ask an Admin to register one");
    expect(screen.queryByRole("link")).toBeNull();
  });
});
