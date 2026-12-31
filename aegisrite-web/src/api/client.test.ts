import { afterEach, describe, expect, it, vi } from "vitest";
import { api, ApiError, apiMaybe, post, qs, SESSION_ENDED_EVENT, setCsrfToken, stream } from "./client";

// A new Response each call: a body can be read only once.
const answer = (status: number, body: unknown) =>
  vi.fn().mockImplementation(async () => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } }));

afterEach(() => {
  vi.unstubAllGlobals();
  setCsrfToken(null);
});

describe("qs", () => {
  it("leaves out empty parameters", () => {
    expect(qs({ product: "RITESYNC", environment: "", kind: undefined, limit: 0, review: null })).toBe("?product=RITESYNC&limit=0");
    expect(qs({ a: undefined })).toBe("");
  });
});

describe("api", () => {
  it("returns the data of a successful answer", async () => {
    vi.stubGlobal("fetch", answer(200, { success: true, data: [1, 2] }));
    await expect(api<number[]>("/api/v1/x")).resolves.toEqual([1, 2]);
  });

  it("throws the backend's error, never answering for it", async () => {
    vi.stubGlobal("fetch", answer(409, { success: false, data: null, error: { code: "NO_PRODUCT_ENDPOINT", message: "Mark one as the product" } }));
    const err = await api("/api/v1/x").catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect(err).toMatchObject({ code: "NO_PRODUCT_ENDPOINT", status: 409, message: "Mark one as the product" });
  });

  it("names each problem the backend lists, not only its headline", async () => {
    const error = { code: "MODEL_INVALID", message: "Fix these first", details: { problems: ["Timeout for whole answers: at least the timeout"] } };
    vi.stubGlobal("fetch", answer(422, { success: false, data: null, error }));
    await expect(api("/api/v1/x")).rejects.toMatchObject({ message: "Fix these first: Timeout for whole answers: at least the timeout" });
  });

  it("throws when a success carries no data, but apiMaybe allows it", async () => {
    vi.stubGlobal("fetch", answer(200, { success: true, data: null }));
    await expect(api("/api/v1/x")).rejects.toMatchObject({ code: "NULL_DATA" });
    await expect(apiMaybe("/api/v1/x")).resolves.toBeNull();
  });

  it("throws on an answer that isn't JSON", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("<html>bad gateway</html>", { status: 502 })));
    await expect(api("/api/v1/x")).rejects.toMatchObject({ code: "HTTP_ERROR", status: 502 });
  });

  it("says the session ended when the backend signs the person out", async () => {
    vi.stubGlobal("fetch", answer(401, { success: false, data: null, error: { code: "SESSION_EXPIRED", message: "Signed out" } }));
    const ended = vi.fn();
    window.addEventListener(SESSION_ENDED_EVENT, ended);
    await api("/api/v1/x").catch(() => undefined);
    window.removeEventListener(SESSION_ENDED_EVENT, ended);
    expect(ended).toHaveBeenCalledOnce();
  });

  it("sends the CSRF token on changes only", async () => {
    const fetch = answer(200, { success: true, data: {} });
    vi.stubGlobal("fetch", fetch);
    setCsrfToken("t0k");
    await api("/api/v1/x");
    await post("/api/v1/y", { reason: "why" });
    const headers = (n: number) => (fetch.mock.calls[n]?.[1] as RequestInit).headers as Headers;
    expect(headers(0).get("X-CSRF-Token")).toBeNull();
    expect(headers(1).get("X-CSRF-Token")).toBe("t0k");
    expect((fetch.mock.calls[1]?.[1] as RequestInit).body).toBe('{"reason":"why"}');
  });
});

describe("stream", () => {
  it("hands over each event, even one split across chunks", async () => {
    const chunks = ['{"type":"conversation","id":"c1"}\n{"type":"to', 'ol","tool":"open_incidents"}\n', '{"type":"answer","text":"done"}'];
    const body = new ReadableStream<Uint8Array>({
      start(c) {
        for (const s of chunks) c.enqueue(new TextEncoder().encode(s));
        c.close();
      },
    });
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(body, { status: 200 })));
    const events: Record<string, unknown>[] = [];
    await stream("/api/v1/ask/stream", {}, (e) => events.push(e));
    expect(events.map((e) => e.type)).toEqual(["conversation", "tool", "answer"]);
  });

  it("throws the backend's error before the stream starts", async () => {
    vi.stubGlobal("fetch", answer(409, { success: false, data: null, error: { code: "TURN_IN_PROGRESS", message: "Still answering" } }));
    await expect(stream("/api/v1/ask/stream", {}, () => undefined)).rejects.toMatchObject({ code: "TURN_IN_PROGRESS" });
  });
});
