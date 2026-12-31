import { describe, expect, it } from "vitest";
import type { ComponentType, LiveComponent, MapRead } from "../api/maps";
import type { Environment } from "../api/types";
import { kindsOf, setupOf, typeIndex } from "./setup";

const type = (key: string, group: ComponentType["group"], need: ComponentType["need"] = null): ComponentType => ({
  key, name: key, group, need, shape: "system", description: "", fields: [], testable: true, connect: [], singleton: false,
});
const TYPES = typeIndex([type("aegis", null), type("backend", "monitored"), type("app", "monitored"), type("loki", "needed", "log"), type("actions", "needed", "actions")]);
const box = (id: string, t: string, values: Record<string, unknown> = {}): LiveComponent => ({
  id, type: t, name: id, x: 0, y: 0, values, secrets: {}, status: "connected", reasons: [], incident_ids: [],
});
const map = (components: LiveComponent[], log: string[] = []): MapRead => ({
  product: "P", environment: "E", version: components.length ? 1 : null, saved_by: null, saved_at: null, reason: null,
  components: [box("aegis", "aegis", { default_owner: "Support" }), ...components], links: [], unmapped_log_components: [], draft: null,
  readiness: [{ need: "log", label: "A log source", without: "", given_by: log }],
});
const env: Environment = { key: "E", display_order: 1, mode: "supervised" };

describe("setupOf", () => {
  it("counts every step done once the map has them", () => {
    const s = setupOf(env, map([box("api", "backend"), box("loki", "loki"), box("act", "actions")], ["loki"]), TYPES);
    expect([s.done, s.of]).toEqual([4, 4]);
    expect(s.actions?.id).toBe("act");
  });

  it("asks a new environment for a log source, its parts and an action endpoint", () => {
    const s = setupOf(env, map([]), TYPES);
    expect(s.steps.filter((x) => !x.done).map((x) => x.label)).toEqual(["A log source", "The application's parts", "An action endpoint"]);
  });
});

describe("kindsOf", () => {
  it("counts an Application service as what it covers", () => {
    expect([...kindsOf(box("a", "app", { covers: "Backend and database" }))].sort()).toEqual(["app", "backend", "database"]);
    expect([...kindsOf(box("a", "app"))].sort()).toEqual(["app", "backend", "frontend"]);
    expect([...kindsOf(box("b", "backend", { covers: "database" }))]).toEqual(["backend"]);
  });
});
