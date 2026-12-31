import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { ActLink } from "../api/act";
import { ApiError } from "../api/client";

const post = vi.fn();
const withFreshSignIn = vi.fn((action: () => Promise<unknown>) => action());
let user: { email: string } | null = { email: "ana@rite.test" };

vi.mock("../api/client", async (original) => ({
  ...(await original<typeof import("../api/client")>()),
  post: (...args: unknown[]) => post(...args),
}));
vi.mock("../session", () => ({
  useSession: () => ({ user, loading: false, withFreshSignIn }),
  SessionProvider: ({ children }: { children: React.ReactNode }) => children,
}));
vi.mock("../pages/SignIn", () => ({ SignIn: () => <p>Sign in to Aegis</p> }));
vi.mock("../console", () => ({ ConsoleProvider: ({ children }: { children: React.ReactNode }) => children, useScope: () => ({}) }));
vi.mock("../shell/Layout", async () => {
  const { Outlet } = await import("react-router-dom");
  return { Layout: () => <Outlet /> };
});
vi.mock("../shell/PendingTitle", () => ({ PendingTitle: () => null }));
vi.mock("../ui/overlays", () => ({ OverlayProvider: ({ children }: { children: React.ReactNode }) => children, useOverlays: () => ({}) }));

import { App } from "../App";
import { Act } from "./Act";

const link = (over: Partial<ActLink> = {}): ActLink => ({
  action: "codefix.approve",
  verb: "Approve the code fix",
  tone: "primary",
  channel: "teams",
  incident: { id: "inc-1", key: "INC-104", title: "Loader stalled", product: "RITESYNC", environment: "STALLION_PROD", priority: "HIGH" },
  lines: ["The retry loop never backs off."],
  input: { name: "reason", label: "Reason", required: true },
  question_id: null,
  expires_at: "2026-11-12T09:30:00Z",
  ...over,
});

const page = (token = "a.b.c") => (
  <MemoryRouter initialEntries={[`/act/${token}`]}>
    <Routes>
      <Route path="act/:token" element={<Act />} />
      <Route path="*" element={<p>elsewhere</p>} />
    </Routes>
  </MemoryRouter>
);

const refuse = (code: string, message: string, status = 400) => post.mockRejectedValueOnce(new ApiError(message, code, status));

beforeEach(() => {
  post.mockReset();
  withFreshSignIn.mockClear();
  user = { email: "ana@rite.test" };
});

describe("the page a Teams or email button opens", () => {
  it("signed out, shows the sign-in and asks the backend nothing", async () => {
    user = null;
    render(
      <MemoryRouter initialEntries={["/act/a.b.c"]}>
        <App />
      </MemoryRouter>,
    );
    expect(await screen.findByText("Sign in to Aegis")).toBeTruthy();
    expect(post).not.toHaveBeenCalled();
  });

  it("signed in, it reaches the page for the token", async () => {
    post.mockResolvedValueOnce(link());
    render(
      <MemoryRouter initialEntries={["/act/a.b.c"]}>
        <App />
      </MemoryRouter>,
    );
    expect(await screen.findByText("Approve the code fix?")).toBeTruthy();
    expect(post).toHaveBeenCalledWith("/api/v1/act-links:resolve", { token: "a.b.c" });
  });

  it("names an invalid, expired or used link, and one with nothing left to do", async () => {
    const cases: [string, string][] = [
      ["ACT_LINK_INVALID", "This link isn't valid"],
      ["ACT_LINK_EXPIRED", "This link has expired"],
      ["ACT_LINK_USED", "This link was already used"],
      ["ACT_NOT_WAITING", "There is nothing left to do here"],
      ["SELF_APPROVAL", "Someone else must decide this"],
    ];
    for (const [code, heading] of cases) {
      post.mockReset();
      refuse(code, `backend says ${code}`);
      const { unmount } = render(page());
      expect((await screen.findByRole("alert")).textContent).toContain(heading);
      expect(screen.getByRole("alert").textContent).toContain(`backend says ${code}`);
      expect(screen.queryByRole("button", { name: /confirm/i })).toBeNull();
      unmount();
    }
  });

  it("shows what it would do and acts only on Confirm, with a reason", async () => {
    post.mockResolvedValueOnce(link());
    render(page());
    expect(await screen.findByText("Approve the code fix?")).toBeTruthy();
    expect(screen.getByText("INC-104")).toBeTruthy();
    expect(screen.getByText("The retry loop never backs off.")).toBeTruthy();
    const button = screen.getByRole("button", { name: /confirm: approve the code fix/i }) as HTMLButtonElement;
    expect(button.disabled).toBe(true); // no reason yet
    expect(post).toHaveBeenCalledTimes(1); // only the resolve

    fireEvent.change(screen.getByLabelText("Reason"), { target: { value: "ok" } });
    expect(button.disabled).toBe(true); // 3 characters at least
    fireEvent.change(screen.getByLabelText("Reason"), { target: { value: "  Looks right to me  " } });
    expect(button.disabled).toBe(false);

    post.mockResolvedValueOnce({ action: "codefix.approve", incident_id: "inc-1", message: "The code fix is approved.", settled: true });
    fireEvent.click(button);
    expect((await screen.findByRole("status")).textContent).toContain("The code fix is approved.");
    expect(post).toHaveBeenLastCalledWith("/api/v1/act-links:confirm", { token: "a.b.c", reason: "Looks right to me" });
    expect(withFreshSignIn).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("link", { name: /open inc-104/i }).getAttribute("href")).toBe("/incident/inc-1");
  });

  it("asks for a recent sign-in through the session, as the console's buttons do", async () => {
    post.mockResolvedValueOnce(link({ tone: "danger", verb: "Reject the code fix" }));
    render(page());
    await screen.findByText("Reject the code fix?");
    fireEvent.change(screen.getByLabelText("Reason"), { target: { value: "Too risky" } });
    post.mockResolvedValueOnce({ action: "codefix.reject", incident_id: "inc-1", message: "Rejected.", settled: true });
    fireEvent.click(screen.getByRole("button", { name: /confirm: reject the code fix/i }));
    await screen.findByRole("status");
    expect(withFreshSignIn).toHaveBeenCalledTimes(1);
  });

  it("keeps the form and says why when the backend refuses, such as the second-person rule", async () => {
    post.mockResolvedValueOnce(link());
    render(page());
    await screen.findByText("Approve the code fix?");
    fireEvent.change(screen.getByLabelText("Reason"), { target: { value: "Looks right" } });
    refuse("SELF_APPROVAL", "You raised this incident, so someone else must decide it", 403);
    fireEvent.click(screen.getByRole("button", { name: /confirm/i }));
    await waitFor(() => expect(screen.getByRole("alert").textContent).toContain("someone else must decide it"));
    expect((screen.getByLabelText("Reason") as HTMLTextAreaElement).value).toBe("Looks right");
    expect((screen.getByRole("button", { name: /confirm/i }) as HTMLButtonElement).disabled).toBe(false);
  });

  it("turns into the used-link message when the link was spent meanwhile", async () => {
    post.mockResolvedValueOnce(link());
    render(page());
    await screen.findByText("Approve the code fix?");
    fireEvent.change(screen.getByLabelText("Reason"), { target: { value: "Looks right" } });
    refuse("ACT_LINK_USED", "This link was already used", 409);
    fireEvent.click(screen.getByRole("button", { name: /confirm/i }));
    expect((await screen.findByRole("alert")).textContent).toContain("This link was already used");
    expect(screen.queryByLabelText("Reason")).toBeNull();
  });

  it("answers the coding agent's question, sending the question the page showed", async () => {
    post.mockResolvedValueOnce(
      link({
        action: "question.answer",
        verb: "Answer the coding agent",
        lines: ["Which table?"],
        input: { name: "text", label: "Your answer", required: true },
        question_id: "q-1",
      }),
    );
    render(page());
    expect(await screen.findByText("Which table?")).toBeTruthy();
    fireEvent.change(screen.getByLabelText("Your answer"), { target: { value: "STG_O2C_ORDERS" } });
    post.mockResolvedValueOnce({ action: "question.answer", incident_id: "inc-1", message: "Answered.", settled: true });
    fireEvent.click(screen.getByRole("button", { name: /confirm/i }));
    await screen.findByRole("status");
    expect(post).toHaveBeenLastCalledWith("/api/v1/act-links:confirm", { token: "a.b.c", text: "STG_O2C_ORDERS", question_id: "q-1" });
  });

  it("lets a note stay empty for Confirm resolved", async () => {
    post.mockResolvedValueOnce(
      link({ action: "env.resolved", verb: "Confirm the environment is fixed", input: { name: "note", label: "Note (optional)", required: false } }),
    );
    render(page());
    await screen.findByText("Confirm the environment is fixed?");
    const button = screen.getByRole("button", { name: /confirm: confirm the environment/i }) as HTMLButtonElement;
    expect(button.disabled).toBe(false);
    post.mockResolvedValueOnce({ action: "env.resolved", incident_id: "inc-1", message: "Confirmed.", settled: true });
    fireEvent.click(button);
    await screen.findByRole("status");
    expect(post).toHaveBeenLastCalledWith("/api/v1/act-links:confirm", { token: "a.b.c", note: "" });
  });
});
