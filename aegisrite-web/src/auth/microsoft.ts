/* Signing in with Microsoft from the browser, the way the other Rite consoles do: Entra's authorisation code flow with
   PKCE for a single-page app. The browser goes to Microsoft and comes back to this page's own address (the origin, which
   is what the Azure app registers for single-page apps); it swaps the code for tokens itself, with no secret, and hands
   the ID token to the backend, which checks it and starts the session. Only people an Admin added get in. */

import { post } from "../api/client";
import type { MicrosoftConfig, MicrosoftStart, SessionInfo } from "../api/auth";

const AUTHORITY = "https://login.microsoftonline.com";
const SCOPES = "openid profile email User.Read";
const STORE = "aegis.microsoft";

interface Pending {
  verifier: string;
  state: string;
  stepUp: boolean;
  returnTo: string;
}

const b64url = (bytes: Uint8Array) => btoa(String.fromCharCode(...bytes)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
const random = (n: number) => b64url(crypto.getRandomValues(new Uint8Array(n)));

async function challengeFor(verifier: string): Promise<string> {
  return b64url(new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier))));
}

/** Where Entra sends the browser back: this page's own address, exactly as registered for the single-page app. */
export const redirectUri = () => window.location.origin;

/** What a failed sign-in says, in words a person can act on. */
export function microsoftErrorMessage(text: string | undefined): string {
  const t = text ?? "";
  if (/AADSTS50011|redirect_uri/i.test(t)) return "This address isn't registered for Microsoft sign-in yet. Ask an administrator to add it.";
  if (/NOT_A_PERSON|hasn't been added/i.test(t)) return "That Microsoft account hasn't been added to Aegis. Ask an Admin to add you.";
  if (/AADSTS65001|consent/i.test(t)) return "Microsoft needs your administrator's consent for this app before anyone can sign in.";
  if (/SSO_START_MISSING|SSO_NONCE_EXPIRED/.test(t)) return "That sign-in expired or didn't start in this browser. Try signing in again.";
  if (/ID_TOKEN_STALE|ID_TOKEN_REPLAYED/.test(t)) return "That Microsoft sign-in was too old or already used. Try signing in again.";
  if (/access_denied|cancel/i.test(t)) return "The Microsoft sign-in was cancelled.";
  return t ? `Microsoft sign-in didn't complete: ${t}` : "Microsoft sign-in didn't complete.";
}

/** Sends the browser to Microsoft. `stepUp` asks for a fresh sign-in, whatever Microsoft's own session says. */
export async function startMicrosoftSignIn(cfg: MicrosoftConfig, options: { stepUp?: boolean; returnTo?: string } = {}): Promise<void> {
  // The backend makes the nonce and keeps it, tied to this browser by a short-lived cookie, so a stolen ID token can't be
  // replayed from another machine.
  const { nonce } = await post<MicrosoftStart>("/api/v1/auth/microsoft/start");
  const pending: Pending = {
    verifier: random(48),
    state: random(24),
    stepUp: !!options.stepUp,
    returnTo: options.returnTo ?? window.location.hash,
  };
  sessionStorage.setItem(STORE, JSON.stringify(pending));
  const query = new URLSearchParams({
    client_id: cfg.client_id,
    response_type: "code",
    redirect_uri: redirectUri(),
    response_mode: "query",
    scope: SCOPES,
    state: pending.state,
    nonce,
    code_challenge: await challengeFor(pending.verifier),
    code_challenge_method: "S256",
  });
  if (pending.stepUp) {
    query.set("prompt", "login");
    query.set("max_age", "0");
  }
  window.location.assign(`${AUTHORITY}/${cfg.tenant_id}/oauth2/v2.0/authorize?${query.toString()}`);
}

/** True when this page load is Microsoft sending the browser back. */
export const isMicrosoftReturn = () => {
  const q = new URLSearchParams(window.location.search);
  return !!sessionStorage.getItem(STORE) && !!q.get("state") && (!!q.get("code") || !!q.get("error"));
};

/** Finishes a sign-in Microsoft just sent the browser back from: the session, or an error to show. */
export async function finishMicrosoftSignIn(cfg: MicrosoftConfig): Promise<{ session: SessionInfo; returnTo: string }> {
  const q = new URLSearchParams(window.location.search);
  const stored = sessionStorage.getItem(STORE);
  sessionStorage.removeItem(STORE);
  // Back to a clean address either way, so a reload never replays the code.
  window.history.replaceState(null, "", window.location.pathname + window.location.hash);
  if (!stored) throw new Error("This sign-in didn't start here. Try again.");
  const pending = JSON.parse(stored) as Pending;
  if (q.get("error")) throw new Error(q.get("error_description") ?? q.get("error") ?? "");
  if (q.get("state") !== pending.state || !q.get("code")) throw new Error("The sign-in answer doesn't match this browser. Try again.");

  let tokens: { id_token?: string; access_token?: string; error?: string; error_description?: string };
  try {
    const response = await fetch(`${AUTHORITY}/${cfg.tenant_id}/oauth2/v2.0/token`, {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({
        client_id: cfg.client_id,
        grant_type: "authorization_code",
        code: q.get("code") as string,
        redirect_uri: redirectUri(),
        code_verifier: pending.verifier,
        scope: SCOPES,
      }),
    });
    tokens = await response.json();
  } catch {
    throw new Error("Microsoft could not be reached. Try again in a moment.");
  }
  if (!tokens.id_token) throw new Error(tokens.error_description ?? tokens.error ?? "Microsoft gave no sign-in token.");
  const session = await post<SessionInfo>("/api/v1/auth/microsoft", {
    id_token: tokens.id_token,
    access_token: tokens.access_token ?? null,
    step_up: pending.stepUp,
  });
  return { session, returnTo: pending.returnTo };
}
