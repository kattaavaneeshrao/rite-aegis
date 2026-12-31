/* The email notification channel (aegisrite-service app/api/v1/notification_email.py). Admins only. The password is never
   returned: only whether one is set and its last characters. */

import { api, post, put } from "./client";

export interface EmailEvent {
  kind: string;
  label: string;
  enabled: boolean;
}

export interface EmailSettings {
  /** "settings" (saved in the console) or "environment" (the server's SMTP_* values). */
  source: "settings" | "environment";
  enabled: boolean;
  configured: boolean;
  host: string;
  port: number;
  security: "STARTTLS" | "TLS" | "None";
  username: string;
  sender: string;
  password_set: boolean;
  password_hint: string;
  recipients: string[];
  include_involved: boolean;
  min_priority: string;
  events: EmailEvent[];
  updated_by: string | null;
  updated_at: string | null;
}

export interface EmailSettingsIn {
  enabled: boolean;
  host: string;
  port: number;
  security: EmailSettings["security"];
  username: string;
  /** Leave out to keep the saved password; "" removes it. */
  password?: string;
  sender: string;
  recipients: string[];
  include_involved: boolean;
  min_priority: string;
  events: string[];
  reason: string;
}

export interface EmailTest {
  ok: boolean;
  detail: string;
  latency_ms: number;
}

export const emailSettingsKey = ["settings", "notifications", "email"] as const;
const URL = "/api/v1/settings/notifications/email";

export const fetchEmailSettings = () => api<EmailSettings>(URL);
export const saveEmailSettings = (body: EmailSettingsIn) => put<EmailSettings>(URL, body);
export const sendTestEmail = (to: string[]) => post<EmailTest>(`${URL}/test`, to.length ? { to } : {});
