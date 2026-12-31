/* Display settings (the prototype's Display page): this browser only, so they live in localStorage. Every read and
   write is guarded: storage can be unavailable, and the console then shows its defaults. */

import { useSyncExternalStore } from "react";

export interface Prefs {
  theme: "dark" | "light";
  timeZone: "UTC" | "IST" | "US_ET" | "US_PT";
  timeStyle: "24h" | "12h";
}

const KEY = "aegis.display";
const DEFAULTS: Prefs = { theme: "dark", timeZone: "UTC", timeStyle: "24h" };
const listeners = new Set<() => void>();

function read(): Prefs {
  try {
    const raw = window.localStorage.getItem(KEY);
    return raw ? { ...DEFAULTS, ...(JSON.parse(raw) as Partial<Prefs>) } : DEFAULTS;
  } catch {
    return DEFAULTS;
  }
}

let current: Prefs = read();

export const prefs = (): Prefs => current;

export function setPrefs(change: Partial<Prefs>): void {
  current = { ...current, ...change };
  try {
    window.localStorage.setItem(KEY, JSON.stringify(current));
  } catch {
    // kept for this page's life only
  }
  document.documentElement.dataset.theme = current.theme;
  listeners.forEach((l) => l());
}

export function usePrefs(): Prefs {
  return useSyncExternalStore(
    (l) => {
      listeners.add(l);
      return () => listeners.delete(l);
    },
    prefs,
    prefs,
  );
}

export function applyTheme(): void {
  document.documentElement.dataset.theme = current.theme;
}
