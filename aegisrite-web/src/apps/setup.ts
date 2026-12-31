/* How far one environment is set up, read from its saved System Map (the prototype's envSetup). A saved map's boxes
   were tested before it could be saved. */

import type { ComponentType, LiveComponent, MapRead } from "../api/maps";
import type { Environment } from "../api/types";

export interface Step {
  label: string;
  done: boolean;
  text: string;
  /** Where the step is done: on the map. */
  act: "map" | null;
}

export interface Setup {
  map: MapRead;
  log: string | null;
  actions: LiveComponent | null;
  owner: string | null;
  boxes: LiveComponent[];
  steps: Step[];
  done: number;
  of: number;
}

export const typeIndex = (types: ComponentType[] | undefined): Record<string, ComponentType> =>
  Object.fromEntries((types ?? []).map((t) => [t.key, t]));

/** The kinds a box stands for: its own type, and for an Application service what it covers (app/integrations/boxes.py). */
export function kindsOf(box: { type: string; values: Record<string, unknown> }): Set<string> {
  const kinds = new Set([box.type]);
  if (box.type === "app") {
    const covers = String(box.values.covers ?? "Frontend and backend").toLowerCase();
    for (const k of ["frontend", "backend", "database"]) if (covers.includes(k)) kinds.add(k);
  }
  return kinds;
}

export function setupOf(_e: Environment, map: MapRead, types: Record<string, ComponentType>): Setup {
  const log = map.readiness.find((r) => r.need === "log")?.given_by[0] ?? null;
  const actions = map.components.find((c) => types[c.type]?.need === "actions") ?? null;
  const owner = (map.components.find((c) => c.type === "aegis")?.values.default_owner as string | undefined) || null;
  const boxes = map.components.filter((c) => types[c.type]?.group === "monitored");
  const steps: Step[] = [
    {
      label: "A log source",
      done: !!log,
      text: log ? `${log}, tested and saved` : "Add a Loki box to the map, test it and save. Until then nothing is detected here.",
      act: "map",
    },
    {
      label: "The application's parts",
      done: boxes.length > 0,
      text: boxes.length
        ? `${boxes.length} box${boxes.length > 1 ? "es" : ""} on the map`
        : "Add a Frontend, Backend and Database, or one Application service, so incidents land on a box and probes run.",
      act: "map",
    },
    {
      label: "A default owner",
      done: !!owner,
      text: owner ?? "Set on the Aegis box: told about incidents that no box's owner covers.",
      act: "map",
    },
    {
      label: "An action endpoint",
      done: !!actions,
      text: actions ? `Approved fixes call ${actions.name}` : "Add the application's Action endpoint so approved fixes can run.",
      act: "map",
    },
  ];
  return { map, log, actions, owner, boxes, steps, done: steps.filter((s) => s.done).length, of: steps.length };
}
