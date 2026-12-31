/* The Oversight watch on an incident list row: a code fix that resolved it keeps it open for seven days. */

import type { IncidentListItem } from "../api/types";
import { Chip } from "../ui/kit";

/** "4d 3h left", "5h 20m left", "12m left"; "ending" once the time has passed (the next check closes it). */
export function watchLeft(until: string, now = Date.now()): string {
  const minutes = Math.floor((new Date(until).getTime() - now) / 60_000);
  if (!Number.isFinite(minutes) || minutes <= 0) return "ending";
  const d = Math.floor(minutes / 1440);
  const h = Math.floor((minutes % 1440) / 60);
  const m = minutes % 60;
  const text = d ? `${d}d ${h}h` : h ? `${h}h ${m}m` : `${m}m`;
  return `${text} left`;
}

/** The chip for a watching incident, or "came back" when the fix did not hold; nothing for the rest. */
export function WatchChip({ i, now }: { i: Pick<IncidentListItem, "watch_status" | "watch_until" | "status">; now?: number }) {
  if (i.watch_status === "watching" && i.watch_until)
    return <Chip tone="info">watching · {watchLeft(i.watch_until, now)}</Chip>;
  if ((i.watch_status === "reopened" || i.watch_status === "flagged") && i.status !== "CLOSED" && i.status !== "RESOLVED")
    return <Chip tone="warn">came back</Chip>;
  return null;
}
