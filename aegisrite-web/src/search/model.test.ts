import { beforeEach, describe, expect, it } from "vitest";
import type { Product } from "../api/types";
import { commandsFor, itemOfHit, loadRecent, rememberItem, type SearchHit } from "./model";

const products = [
  { key: "RITESYNC", name: "RiteSync", environments: [{ key: "LOCAL_STACK" }, { key: "PROD" }] },
  { key: "OTHER", name: "Other App", environments: [{ key: "DEV" }] },
] as unknown as Product[];

const hit = (h: Partial<SearchHit>): SearchHit => ({
  kind: "incident",
  id: "1",
  title: "t",
  subtitle: "",
  product: null,
  environment: null,
  component_id: null,
  incident_id: null,
  score: 1,
  ...h,
});

beforeEach(() => window.localStorage.clear());

describe("commands", () => {
  it("lists the navigation commands when nothing is typed", () => {
    const labels = commandsFor("", { products }).map((c) => c.label);
    expect(labels).toEqual(["Go to Inbox", "Go to Incidents", "Go to System Health", "Go to System Map", "Go to Settings"]);
  });

  it("filters them by what is typed", () => {
    expect(commandsFor("health", { products }).map((c) => c.to)).toEqual(["/health"]);
  });

  it("opens the System Map for an application and environment", () => {
    const [c] = commandsFor("open system map for ritesync prod", { products });
    expect(c).toMatchObject({ label: "Open System Map for RiteSync PROD", to: "/map", scope: { product: "RITESYNC", env: "PROD" } });
    expect(commandsFor("open system map for ritesync local stack", { products })[0]?.scope).toEqual({ product: "RITESYNC", env: "LOCAL_STACK" });
  });

  it("offers Approve only on an incident with a pending approval, for someone who can approve", () => {
    const ctx = { products, incidentId: "abc", pendingApproval: true, canApprove: true };
    expect(commandsFor("appr", ctx)[0]).toMatchObject({ label: "Approve", to: "/incident/abc" });
    expect(commandsFor("approve", { ...ctx, pendingApproval: false })).toEqual([]);
    expect(commandsFor("approve", { ...ctx, canApprove: false })).toEqual([]);
    expect(commandsFor("approve", { products })).toEqual([]);
  });
});

describe("results", () => {
  it("open the right page", () => {
    expect(itemOfHit(hit({ id: "i1" })).to).toBe("/incident/i1");
    expect(itemOfHit(hit({ kind: "pull_request", id: "https://x/pull/1", incident_id: "i2" })).to).toBe("/incident/i2");
    expect(itemOfHit(hit({ kind: "environment", product: "RITESYNC", environment: "PROD" })).scope).toEqual({ product: "RITESYNC", env: "PROD" });
    expect(itemOfHit(hit({ kind: "component", id: "c1", component_id: "c1", product: "A", environment: "B" })).to).toBe("/map?component=c1");
  });
});

describe("recent items", () => {
  it("keep the latest first, once each, at most six", () => {
    for (let i = 0; i < 8; i++) rememberItem({ key: `k${i}`, group: "x", label: `L${i}`, to: "/x" });
    rememberItem({ key: "k5", group: "x", label: "L5", to: "/x" });
    const keys = loadRecent().map((r) => r.key);
    expect(keys).toHaveLength(6);
    expect(keys[0]).toBe("k5");
    expect(new Set(keys).size).toBe(6);
  });

  it("survive junk in storage", () => {
    window.localStorage.setItem("aegis.search.recent", "{not json");
    expect(loadRecent()).toEqual([]);
  });
});
