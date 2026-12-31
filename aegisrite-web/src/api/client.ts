/**
 * Calls the Aegis API (aegisrite-service, /api/v1). Signing in is a session cookie the browser sends by itself; the
 * console never holds a token. Requests that change something carry the session's CSRF token. Requests the console
 * makes on its own, such as polling, are marked as background so they don't keep an idle session alive.
 *
 * A failure is thrown, always: the console shows it where the data would be. It never answers for the backend.
 */

export interface ApiEnvelope<T> {
  success: boolean;
  data: T | null;
  error?: { code: string; message: string; details?: Record<string, unknown> } | null;
}

const ACTIVE_WINDOW_MS = 60_000;
const SAFE_METHODS = new Set(["GET", "HEAD", "OPTIONS"]);
// Answers that mean the person is no longer signed in.
const SIGNED_OUT_CODES = new Set(["SESSION_EXPIRED", "INVALID_SESSION", "MISSING_CREDENTIALS", "NO_SESSION"]);
export const SESSION_ENDED_EVENT = "aegis:session-ended";

let csrfToken: string | null = null;
let lastInteraction = Date.now();

export function setCsrfToken(token: string | null): void {
  csrfToken = token;
}

/** Called on every click and key press: the person is active. */
export function noteInteraction(): void {
  lastInteraction = Date.now();
}

export class ApiError extends Error {
  constructor(
    message: string,
    readonly code: string,
    readonly status: number,
    readonly details?: Record<string, unknown>,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

function headersFor(method: string, init?: HeadersInit, json = true): Headers {
  const headers = new Headers(init);
  if (json) headers.set("Content-Type", "application/json");
  headers.set("X-Correlation-ID", crypto.randomUUID());
  if (!SAFE_METHODS.has(method) && csrfToken) headers.set("X-CSRF-Token", csrfToken);
  if (Date.now() - lastInteraction > ACTIVE_WINDOW_MS) headers.set("X-Aegis-Background", "1");
  return headers;
}

function failure(status: number, body: ApiEnvelope<unknown> | null, endpoint: string): ApiError {
  const code = body?.error?.code ?? "HTTP_ERROR";
  let message = body?.error?.message ?? `${endpoint} answered ${status}`;
  // "Fix these first" alone says nothing: name what to fix.
  const problems = body?.error?.details?.problems;
  if (Array.isArray(problems) && problems.length) message = `${message}: ${problems.join("; ")}`;
  if (status === 401 && SIGNED_OUT_CODES.has(code)) {
    window.dispatchEvent(new CustomEvent(SESSION_ENDED_EVENT, { detail: code }));
  }
  return new ApiError(message, code, status, body?.error?.details);
}

export async function api<T>(endpoint: string, options: RequestInit = {}): Promise<T> {
  const method = (options.method ?? "GET").toUpperCase();
  const response = await fetch(endpoint, {
    ...options,
    method,
    headers: headersFor(method, options.headers),
    credentials: "same-origin",
  });
  const body = (await response.json().catch(() => null)) as ApiEnvelope<T> | null;
  if (!response.ok || !body?.success) throw failure(response.status, body, endpoint);
  if (body.data === null) throw new ApiError(`${endpoint} answered with no data`, "NULL_DATA", response.status);
  return body.data;
}

/** For endpoints whose answer may be empty (null data), such as the latest commentary before the first one. */
export async function apiMaybe<T>(endpoint: string): Promise<T | null> {
  const response = await fetch(endpoint, { headers: headersFor("GET"), credentials: "same-origin" });
  const body = (await response.json().catch(() => null)) as ApiEnvelope<T> | null;
  if (!response.ok || !body?.success) throw failure(response.status, body, endpoint);
  return body.data;
}

export const post = <T>(endpoint: string, body?: unknown) =>
  api<T>(endpoint, { method: "POST", body: body === undefined ? undefined : JSON.stringify(body) });
export const put = <T>(endpoint: string, body: unknown) => api<T>(endpoint, { method: "PUT", body: JSON.stringify(body) });
export const patch = <T>(endpoint: string, body: unknown) =>
  api<T>(endpoint, { method: "PATCH", body: JSON.stringify(body) });
export const del = <T>(endpoint: string, body?: unknown) =>
  api<T>(endpoint, { method: "DELETE", body: body === undefined ? undefined : JSON.stringify(body) });

/** Query parameters, leaving out empty ones. */
export function qs(params: Record<string, string | number | boolean | null | undefined>): string {
  const found = Object.entries(params).filter(([, v]) => v !== undefined && v !== null && v !== "");
  return found.length ? `?${new URLSearchParams(found.map(([k, v]) => [k, String(v)])).toString()}` : "";
}

/**
 * A streamed answer, one JSON event per line (Ask Aegis). Each event is handed over as it arrives; an error before
 * the stream starts is thrown like any other.
 */
export async function stream(endpoint: string, body: unknown, onEvent: (event: Record<string, unknown>) => void): Promise<void> {
  const response = await fetch(endpoint, {
    method: "POST",
    headers: headersFor("POST"),
    body: JSON.stringify(body),
    credentials: "same-origin",
  });
  if (!response.ok || !response.body) {
    const envelope = (await response.json().catch(() => null)) as ApiEnvelope<unknown> | null;
    throw failure(response.status, envelope, endpoint);
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffered = "";
  for (;;) {
    const { value, done } = await reader.read();
    buffered += decoder.decode(value ?? new Uint8Array(), { stream: !done });
    let newline = buffered.indexOf("\n");
    while (newline >= 0) {
      const line = buffered.slice(0, newline).trim();
      buffered = buffered.slice(newline + 1);
      if (line) onEvent(JSON.parse(line) as Record<string, unknown>);
      newline = buffered.indexOf("\n");
    }
    if (done) break;
  }
  // The last event, when the stream ended without a newline after it.
  const rest = buffered.trim();
  if (rest) onEvent(JSON.parse(rest) as Record<string, unknown>);
}
