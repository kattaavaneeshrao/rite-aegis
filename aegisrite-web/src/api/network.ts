/* The hosts Aegis may reach over plain http: Aegis's own from .env, and those an Admin allows under Governance. */

import { api, post } from "./client";

export interface HttpHost {
  host: string;
  reason: string;
  added_by: string;
  added_at: string;
}

export interface HttpHosts {
  /** Aegis's own services, allowed in .env; shown, not changed here. */
  from_env: string[];
  hosts: HttpHost[];
}

export const httpHostsKey = ["network", "http-hosts"] as const;

export const fetchHttpHosts = () => api<HttpHosts>("/api/v1/network/http-hosts");

export const allowHttpHost = (host: string, reason: string) => post<HttpHosts>("/api/v1/network/http-hosts", { host, reason });

export const removeHttpHost = (host: string, reason: string) =>
  post<HttpHosts>(`/api/v1/network/http-hosts/${encodeURIComponent(host)}:delete`, { reason });

/** The host a map blocker asks an Admin to allow over plain http, if it is that blocker. */
export function hostToAllow(blocker: string): string | null {
  return /unless an Admin allows plain http to (\S+) \(/.exec(blocker)?.[1] ?? null;
}
