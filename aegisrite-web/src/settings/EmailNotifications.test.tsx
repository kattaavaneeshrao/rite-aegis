import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { EmailSettings } from "../api/emailSettings";

const api = vi.fn();
const put = vi.fn();
const post = vi.fn();
const ask = vi.fn();
const toast = vi.fn();

vi.mock("../api/client", async (original) => ({
  ...(await original<typeof import("../api/client")>()),
  api: (...a: unknown[]) => api(...a),
  put: (...a: unknown[]) => put(...a),
  post: (...a: unknown[]) => post(...a),
}));
vi.mock("../session", () => ({ useSession: () => ({ withFreshSignIn: (f: () => unknown) => f() }) }));
vi.mock("../ui/overlays", () => ({ useOverlays: () => ({ ask, toast }) }));

import { expectAccessible } from "../test/a11y";
import { EmailNotifications, parseAddresses } from "./EmailNotifications";

const kinds: [string, string, boolean][] = [
  ["opened", "Incident opened", true],
  ["approval_requested", "Approval needed", true],
  ["watch_closed", "Watch closed, the error did not come back", false],
];

const saved: EmailSettings = {
  source: "settings",
  enabled: true,
  configured: true,
  host: "smtp.example.com",
  port: 587,
  security: "STARTTLS",
  username: "mailer",
  sender: "aegis@example.com",
  password_set: true,
  password_hint: "4321",
  recipients: ["ops@example.com"],
  include_involved: true,
  min_priority: "High",
  events: kinds.map(([kind, label, enabled]) => ({ kind, label, enabled })),
  updated_by: "admin@example.com",
  updated_at: "2026-11-18T10:00:00Z",
};

function mount() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <EmailNotifications />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  [api, put, post, ask, toast].forEach((m) => m.mockReset());
  api.mockResolvedValue(saved);
  ask.mockResolvedValue("Tell the team");
});

describe("Email notifications", () => {
  it("shows the saved values, and the password only as saved with its last characters", async () => {
    const { container } = mount();
    expect(await screen.findByDisplayValue("smtp.example.com")).toBeTruthy();
    expect((screen.getByLabelText("Password") as HTMLInputElement).value).toBe("");
    expect(screen.getByText(/Saved \(ends 4321\)/)).toBeTruthy();
    expect(screen.getByText("On")).toBeTruthy();
    expect((screen.getByLabelText("Incident opened") as HTMLInputElement).checked).toBe(true);
    expect((screen.getByLabelText("Watch closed, the error did not come back") as HTMLInputElement).checked).toBe(false);
    await expectAccessible(container);
  });

  it("saves without a password when none is typed, with the events chosen and the reason", async () => {
    put.mockResolvedValue({ ...saved, port: 465 });
    mount();
    await screen.findByDisplayValue("smtp.example.com");
    fireEvent.change(screen.getByLabelText(/^Port/), { target: { value: "465" } });
    fireEvent.click(screen.getByLabelText("Approval needed"));
    fireEvent.click(screen.getByLabelText("Watch closed, the error did not come back"));
    fireEvent.change(screen.getByLabelText(/Default recipients/), { target: { value: "ops@example.com, oncall@example.com" } });
    fireEvent.click(screen.getByRole("button", { name: "Save email settings" }));
    await waitFor(() => expect(put).toHaveBeenCalled());
    const [url, body] = put.mock.calls[0] as [string, Record<string, unknown>];
    expect(url).toBe("/api/v1/settings/notifications/email");
    expect(body).toMatchObject({
      enabled: true,
      port: 465,
      host: "smtp.example.com",
      recipients: ["ops@example.com", "oncall@example.com"],
      events: ["opened", "watch_closed"],
      reason: "Tell the team",
    });
    expect("password" in body).toBe(false);
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Email settings saved.", "ok"));
  });

  it("sends a typed password, and an empty one when it is removed", async () => {
    put.mockResolvedValue(saved);
    mount();
    await screen.findByDisplayValue("smtp.example.com");
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "new-secret" } });
    fireEvent.click(screen.getByRole("button", { name: "Save email settings" }));
    await waitFor(() => expect(put).toHaveBeenCalledTimes(1));
    expect((put.mock.calls[0]![1] as { password: string }).password).toBe("new-secret");
    fireEvent.click(screen.getByRole("button", { name: "Remove saved password" }));
    expect(screen.getByText(/removed when you save/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Save email settings" }));
    await waitFor(() => expect(put).toHaveBeenCalledTimes(2));
    expect((put.mock.calls[1]![1] as { password: string }).password).toBe("");
  });

  it("does not save a bad address, port or From address, and says why", async () => {
    mount();
    await screen.findByDisplayValue("smtp.example.com");
    const save = screen.getByRole("button", { name: "Save email settings" }) as HTMLButtonElement;
    fireEvent.change(screen.getByLabelText(/Default recipients/), { target: { value: "ops@example.com nobody" } });
    expect(screen.getByRole("alert").textContent).toContain("nobody is not an email address");
    expect(save.disabled).toBe(true);
    fireEvent.change(screen.getByLabelText(/Default recipients/), { target: { value: "ops@example.com" } });
    expect(save.disabled).toBe(false);
    fireEvent.change(screen.getByLabelText(/^From address/), { target: { value: "aegis" } });
    expect(screen.getByText("That is not an email address.")).toBeTruthy();
    expect(save.disabled).toBe(true);
    fireEvent.change(screen.getByLabelText(/^From address/), { target: { value: "aegis@example.com" } });
    fireEvent.change(screen.getByLabelText(/^Port/), { target: { value: "0" } });
    expect(screen.getByText("Use 1 to 65535.")).toBeTruthy();
    expect(save.disabled).toBe(true);
  });

  it("does not save when cancelled at the reason", async () => {
    ask.mockResolvedValue(null);
    mount();
    await screen.findByDisplayValue("smtp.example.com");
    fireEvent.click(screen.getByRole("button", { name: "Save email settings" }));
    await waitFor(() => expect(ask).toHaveBeenCalled());
    expect(put).not.toHaveBeenCalled();
  });

  it("sends a test email to the default recipients, or to the address typed, and shows the answer", async () => {
    post.mockResolvedValueOnce({ ok: true, detail: "Test message sent to ops@example.com", latency_ms: 20 });
    post.mockResolvedValueOnce({ ok: false, detail: "The SMTP server refused the user name or password", latency_ms: 20 });
    mount();
    await screen.findByDisplayValue("smtp.example.com");
    fireEvent.click(screen.getByRole("button", { name: "Send test email" }));
    expect(await screen.findByText(/Test message sent to ops@example.com/)).toBeTruthy();
    expect(post).toHaveBeenLastCalledWith("/api/v1/settings/notifications/email/test", {});
    fireEvent.change(screen.getByLabelText("Send the test to"), { target: { value: "me@example.com" } });
    fireEvent.click(screen.getByRole("button", { name: "Send test email" }));
    expect(await screen.findByText(/Not sent\. The SMTP server refused/)).toBeTruthy();
    expect(post).toHaveBeenLastCalledWith("/api/v1/settings/notifications/email/test", { to: ["me@example.com"] });
  });

  it("shows a failed test as an error when the request itself fails", async () => {
    post.mockRejectedValue(new Error("Too many test emails; wait a minute"));
    mount();
    await screen.findByDisplayValue("smtp.example.com");
    fireEvent.click(screen.getByRole("button", { name: "Send test email" }));
    expect(await screen.findByText(/Too many test emails/)).toBeTruthy();
  });

  it("cannot test before the server and From address are saved, and says where the values come from", async () => {
    api.mockResolvedValue({ ...saved, source: "environment", enabled: false, configured: false, host: "", sender: "", password_set: false, password_hint: "" });
    mount();
    await screen.findByText("Off");
    expect((screen.getByRole("button", { name: "Send test email" }) as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByText("None saved.")).toBeTruthy();
  });

  it("reads addresses split by commas, spaces, semicolons or lines", () => {
    expect(parseAddresses("a@x.com, b@x.com;c@x.com\nd@x.com  ")).toEqual(["a@x.com", "b@x.com", "c@x.com", "d@x.com"]);
  });
});
