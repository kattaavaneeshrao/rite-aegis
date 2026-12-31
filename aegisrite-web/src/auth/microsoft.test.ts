import { afterEach, describe, expect, it, vi } from "vitest";
import { microsoftErrorMessage, startMicrosoftSignIn } from "./microsoft";

const cfg = { tenant_id: "tenant-1", client_id: "client-1" };

afterEach(() => {
  vi.unstubAllGlobals();
  sessionStorage.clear();
});

describe("startMicrosoftSignIn", () => {
  it("asks the backend for the nonce and sends that one to Microsoft", async () => {
    const fetchMock = vi.fn().mockImplementation(
      async () => new Response(JSON.stringify({ success: true, data: { nonce: "server-nonce-1" } }), { status: 200, headers: { "content-type": "application/json" } }),
    );
    vi.stubGlobal("fetch", fetchMock);
    const assign = vi.fn();
    vi.stubGlobal("location", { origin: "https://console.test", hash: "#/", search: "", pathname: "/", assign });

    await startMicrosoftSignIn(cfg);

    const [endpoint, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(endpoint).toBe("/api/v1/auth/microsoft/start");
    expect(init).toMatchObject({ method: "POST", credentials: "same-origin" });
    const url = new URL(assign.mock.calls[0]?.[0] as string);
    expect(url.searchParams.get("nonce")).toBe("server-nonce-1");
    expect(url.searchParams.get("code_challenge_method")).toBe("S256");
    // The nonce is the backend's alone: the browser keeps only its PKCE verifier and state.
    expect(JSON.parse(sessionStorage.getItem("aegis.microsoft") as string)).not.toHaveProperty("nonce");
  });

  it("does not go to Microsoft when the backend gives no nonce", async () => {
    vi.stubGlobal("fetch", vi.fn().mockImplementation(async () => new Response(JSON.stringify({ success: false, data: null, error: { code: "SESSIONS_UNAVAILABLE", message: "down" } }), { status: 503 })));
    const assign = vi.fn();
    vi.stubGlobal("location", { origin: "https://console.test", hash: "", search: "", pathname: "/", assign });
    await expect(startMicrosoftSignIn(cfg)).rejects.toMatchObject({ code: "SESSIONS_UNAVAILABLE" });
    expect(assign).not.toHaveBeenCalled();
  });
});

describe("microsoftErrorMessage", () => {
  it("explains a sign-in that did not start in this browser", () => {
    expect(microsoftErrorMessage("SSO_START_MISSING")).toMatch(/try signing in again/i);
  });
});
