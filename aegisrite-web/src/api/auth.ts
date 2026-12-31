/* Signing in (aegisrite-service app/api/v1/auth.py, story A-02): an email and password, Microsoft from the browser
   (src/auth/microsoft.ts), or either. Only people an Admin added get in. One-time links let people choose their own passwords. */

import { api, post } from "./client";

export type Role = "Admin" | "Operator" | "OnCall" | "SecOps" | "CodeOwner";
export type SignInMethod = "password" | "microsoft";

/** What the browser needs to start a Microsoft sign-in; both are public identifiers. */
export interface MicrosoftConfig {
  tenant_id: string;
  client_id: string;
}

/** The one-time nonce the backend made for this browser's Microsoft sign-in (POST /auth/microsoft/start). */
export interface MicrosoftStart {
  nonce: string;
}

export interface AuthConfig {
  methods: SignInMethod[];
  roles: Role[];
  password_min_length: number;
  microsoft?: MicrosoftConfig | null;
}

export interface SessionInfo {
  email: string;
  name: string;
  roles: Role[];
  provider: "password" | "entra";
  auth_time: string;
  idle_expires_at: string;
  absolute_expires_at: string;
  step_up_minutes: number;
  can_approve: boolean;
  csrf_token: string;
}

/** A password sign-in: a session, or a one-time link to choose a new password first (a password someone else set). */
export interface SignInResult {
  session: SessionInfo | null;
  change_password_token: string | null;
  change_password_expires_at: string | null;
}

export interface PasswordLink {
  email: string;
  name: string;
  purpose: "welcome" | "reset" | "first_sign_in";
  expires_at: string;
}

export interface DirectoryProfile {
  name: string;
  email: string;
  job_title: string | null;
  department: string | null;
  office_location: string | null;
  city: string | null;
  country: string | null;
  company: string | null;
  manager: { name: string; email: string | null } | null;
  has_photo: boolean;
}

export const fetchAuthConfig = () => api<AuthConfig>("/api/v1/auth/config");
export const fetchSession = () => api<SessionInfo>("/api/v1/auth/session");
export const fetchProfile = () => api<DirectoryProfile>("/api/v1/auth/profile");
export const PHOTO_URL = "/api/v1/auth/photo";

export const passwordLogin = (email: string, password: string) => post<SignInResult>("/api/v1/auth/login", { email, password });

/** "Confirm it's you" with your password, for a step that needs a recent sign-in. */
export const confirmPassword = (password: string) => post<SessionInfo>("/api/v1/auth/confirm", { password });

/** Change your own password; your other sessions end and this one starts afresh. */
export const changePassword = (current: string, next: string) =>
  post<SessionInfo>("/api/v1/auth/password", { current_password: current, new_password: next });

export const readPasswordLink = (token: string) => api<PasswordLink>(`/api/v1/auth/password-link/${encodeURIComponent(token)}`);

/** Choose a password with a one-time link. */
export const setPasswordWithLink = (token: string, password: string) =>
  post<PasswordLink>("/api/v1/auth/password-link", { token, new_password: password });

/** The address an Admin hands on: the console's page for choosing a password. */
export const passwordLinkUrl = (token: string) => `${window.location.origin}/#/password?token=${encodeURIComponent(token)}`;

/** Where the browser goes to sign in with Entra, or to sign in again for a sensitive step. */
export const entraUrl = (kind: "login" | "step-up", returnTo: string) =>
  `/api/v1/auth/${kind}?return_to=${encodeURIComponent(returnTo)}`;

/** End the session; returns where to finish signing out of Entra, if anywhere. */
export async function signOut(): Promise<string | null> {
  const result = await post<{ logout_url: string | null }>("/api/v1/auth/logout");
  return result.logout_url;
}
