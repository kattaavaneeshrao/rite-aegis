/* People (aegisrite-service app/api/v1/people.py, story A-02): who may sign in, with which roles. Admins only. */

import { api, patch, post } from "./client";
import type { Role } from "./auth";

export interface Person {
  id: string;
  email: string;
  name: string;
  roles: Role[];
  active: boolean;
  has_password: boolean;
  must_change_password: boolean;
  locked_until: string | null;
  last_sign_in_at: string | null;
  created_by: string;
  created_at: string;
  updated_by: string;
  updated_at: string;
}

/** A one-time link's token, shown to the Admin once to hand on. */
export interface IssuedLink {
  token: string;
  purpose: "welcome" | "reset";
  expires_at: string;
}

export const peopleKey = ["people"] as const;
export const fetchPeople = () => api<Person[]>("/api/v1/people");

/** Someone in the company directory (Microsoft Entra), found by name or address. */
export interface DirectoryPerson {
  name: string;
  email: string;
  job_title: string | null;
  department: string | null;
}

/** `enabled` is false when Aegis has no directory to read: an address is then typed in by hand. */
export const searchDirectory = (q: string) =>
  api<{ enabled: boolean; people: DirectoryPerson[] }>(`/api/v1/people/directory?q=${encodeURIComponent(q)}`);

export const addPerson = (body: { email: string; name: string; roles: Role[]; reason: string }) =>
  post<{ person: Person; link: IssuedLink | null }>("/api/v1/people", body);

export const changePerson = (id: string, body: { name?: string; roles?: Role[]; active?: boolean; reason: string }) =>
  patch<Person>(`/api/v1/people/${id}`, body);

export const resetPassword = (id: string, reason: string) =>
  post<{ person: Person; link: IssuedLink }>(`/api/v1/people/${id}:reset-password`, { reason });
