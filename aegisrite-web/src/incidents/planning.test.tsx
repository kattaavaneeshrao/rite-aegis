import { render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";
import type { Plan, PlanStep, SolutionScope } from "../api/types";
import { DiagnosisScope, groupRounds, PlanningPanel } from "./planning";

const name = (code: string) => ({ A01: "Re-queue table", A03: "Rebuild index" })[code] ?? code;

const ID2 = "3f2b8c1e-5d4a-4e7b-9a10-2c6d8e0f1a23";

const scope = (over: Partial<SolutionScope> = {}): SolutionScope => ({
  affected_boxes: [{ box_id: "b1", name: "orders-db", kind: "database", relation: "linked (depends on)" }],
  related_incidents: [
    { incident_id: ID2, title: "Orders API slow", status: "AWAITING_APPROVAL", component: "orders-api", reason: "same component" },
  ],
  suggested_merge: null,
  ...over,
});

const diagnosis = (props: Parameters<typeof DiagnosisScope>[0]) =>
  render(
    <MemoryRouter>
      <DiagnosisScope {...props} />
    </MemoryRouter>,
  );

describe("the scope in the Diagnosis panel", () => {
  it("lists the affected boxes and the related incidents, linked", () => {
    diagnosis({ scope: scope() });
    expect(screen.getByText("orders-db")).toBeTruthy();
    expect(screen.getByText("database")).toBeTruthy();
    expect(screen.getByText("linked (depends on)")).toBeTruthy();
    expect(screen.getByRole("link", { name: "Orders API slow" }).getAttribute("href")).toBe(`/incident/${ID2}`);
    expect(screen.getByText("awaiting approval")).toBeTruthy();
    expect(screen.getByText(/same component/)).toBeTruthy();
  });

  it("says where an origin box started", () => {
    diagnosis({ scope: scope({ affected_boxes: [{ box_id: "b0", name: "orders-api", kind: "application", relation: "origin" }] }) });
    expect(screen.getByText("where it started")).toBeTruthy();
  });

  it("shows a suggested merge as a link and a note, with no merge button", () => {
    diagnosis({ scope: scope({ suggested_merge: { incident_id: ID2, reason: "Both fail on the same table." } }) });
    const note = screen.getByText(/This may be the same problem as/).closest(".banner")!;
    expect(within(note as HTMLElement).getByRole("link", { name: "Orders API slow" }).getAttribute("href")).toBe(`/incident/${ID2}`);
    expect(note.textContent).toContain("Both fail on the same table.");
    expect(note.textContent).toContain("only a suggestion");
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("says Planning went ahead when Diagnose timed out", () => {
    diagnosis({ scope: scope(), timedOut: true });
    expect(screen.getByText(/Decision agent went ahead before Diagnose agent finished/)).toBeTruthy();
  });

  it("shows nothing for an older solution without a scope", () => {
    const { container } = diagnosis({});
    expect(container.textContent).toBe("");
    const none = diagnosis({ scope: null, timedOut: false });
    expect(none.container.textContent).toBe("");
  });
});

let seq = 0;
const step = (code: string, over: Partial<PlanStep> = {}): PlanStep => ({ code, name: null, parameters: {}, preview: null, outcome: null, ...over });
const plan = (over: Partial<Plan>): Plan => {
  seq += 1;
  return {
    round: 1,
    decision_id: `d${seq}`,
    decision_seq: seq,
    plan_kind: "action_plan",
    steps: [],
    code_change: null,
    no_plan_reason: null,
    fit_score: null,
    tier: "approve",
    instruction: null,
    outcome: "proposed",
    fit: null,
    created_at: "2026-10-29T10:00:00Z",
    ...over,
  };
};
const panel = (props: Partial<Parameters<typeof PlanningPanel>[0]>) => render(<PlanningPanel plans={[]} name={name} {...props} />);
const heads = (container: HTMLElement) => [...container.querySelectorAll("b")].filter((b) => /^Round \d/.test(b.textContent ?? "")).map((b) => b.textContent);

describe("the Planning panel", () => {
  it("shows nothing when there are no plans", () => {
    const { container } = panel({});
    expect(container.textContent).toBe("");
  });

  it("shows an action plan with its steps, tier and fit", () => {
    panel({ plans: [plan({ steps: [step("A03", { preview: "Rebuild idx_orders" })], fit_score: 0.82, tier: "auto" })] });
    expect(screen.getByText("Runbook action")).toBeTruthy();
    expect(screen.getByText("Auto")).toBeTruthy();
    expect(screen.getByText("High fit")).toBeTruthy();
    expect(screen.getByText("A03")).toBeTruthy();
    expect(screen.getByText(/Rebuild index: Rebuild idx_orders/)).toBeTruthy();
  });

  it("shows a code change as a note with its description", () => {
    panel({
      plans: [plan({ plan_kind: "code_change_needed", code_change: "Add a null check in the order importer.", tier: "human" })],
      waitingForCodeFix: true,
    });
    expect(screen.getByText("Code fix")).toBeTruthy();
    expect(screen.getByText(/A change to the product's code is needed/)).toBeTruthy();
    expect(screen.getByText("Add a null check in the order importer.")).toBeTruthy();
    expect(screen.getByText(/Waiting for a code fix\./)).toBeTruthy();
  });

  it("shows why there is no plan", () => {
    panel({ plans: [plan({ plan_kind: "no_plan", no_plan_reason: "the fault cleared on its own", tier: "investigate" })] });
    expect(screen.getByText("No fix")).toBeTruthy();
    expect(screen.getByText(/the fault cleared on its own/)).toBeTruthy();
  });

  it("uses the step name when the service gives one, and the action's name otherwise", () => {
    panel({ plans: [plan({ steps: [step("A01", { name: "Requeue stuck orders" }), step("A03")] })] });
    expect(screen.getByText("Requeue stuck orders")).toBeTruthy();
    expect(screen.queryByText("Re-queue table")).toBeNull();
    expect(screen.getByText("Rebuild index")).toBeTruthy();
  });

  it("shows no tier chip when the proposal has none", () => {
    panel({ plans: [plan({ tier: null })] });
    expect(screen.queryByText("Approve")).toBeNull();
    expect(screen.getByText("Runbook action")).toBeTruthy();
  });

  it("explains a code fix wait even before any round is listed", () => {
    panel({ waitingForCodeFix: true });
    expect(screen.getByText(/Waiting for a code fix\./)).toBeTruthy();
  });

  it("shows the newest round first and the earlier rounds, each with its instruction quoted", () => {
    const { container } = panel({
      plans: [
        plan({ round: 1, steps: [step("A01")] }),
        plan({ round: 2, steps: [step("A03")], instruction: "Do not touch the orders table" }),
        plan({ round: 3, plan_kind: "no_plan", no_plan_reason: "nothing else is safe", instruction: "Try something gentler" }),
      ],
    });
    expect(screen.getByText("3 rounds")).toBeTruthy();
    expect(heads(container)).toEqual(["Round 3", "Round 2", "Round 1"]);
    const quotes = [...container.querySelectorAll("blockquote.quote")].map((q) => q.textContent);
    expect(quotes).toEqual(["Try something gentler", "Do not touch the orders table"]);
    expect(container.querySelector("details")?.textContent).toContain("Round 2");
  });

  describe("when a round has more than one proposal", () => {
    const duplicated = () => [
      plan({ round: 1, steps: [step("A01")] }),
      plan({ round: 2, steps: [step("A01", { preview: "first try" })], instruction: "Be gentle" }),
      plan({ round: 2, steps: [step("A03", { preview: "re-check" })], instruction: "Be gentle" }),
      plan({ round: 2, plan_kind: "no_plan", no_plan_reason: "the fault cleared", instruction: "Be gentle" }),
    ];

    it("groups them: the latest proposal is the round, the rest are its history", () => {
      const rounds = groupRounds(duplicated());
      expect(rounds.map((r) => r.round)).toEqual([2, 1]);
      expect(rounds[0]!.latest.plan_kind).toBe("no_plan");
      expect(rounds[0]!.earlier.map((p) => p.steps[0]!.preview)).toEqual(["first try", "re-check"]);
      expect(rounds[1]!.earlier).toEqual([]);
    });

    it("orders by decision order even if the list arrives out of order", () => {
      const [r2] = groupRounds([...duplicated()].reverse());
      expect(r2!.latest.plan_kind).toBe("no_plan");
      expect(r2!.earlier.map((p) => p.steps[0]!.preview)).toEqual(["first try", "re-check"]);
    });

    it("never labels two cards Round 2", () => {
      const { container } = panel({ plans: duplicated() });
      expect(heads(container)).toEqual(["Round 2", "Round 1"]);
      expect(screen.getByText("2 rounds")).toBeTruthy();
    });

    it("shows the latest proposal as the round and keeps the earlier ones inside that round", () => {
      const { container } = panel({ plans: duplicated() });
      const round2 = container.querySelector("section > div:not(.panel__head)") as HTMLElement;
      expect(round2.textContent).toContain("the fault cleared");
      const history = round2.querySelector("details")!;
      expect(history.textContent).toContain("Earlier proposals in this round (2)");
      expect(history.textContent).toContain("first try");
      expect(history.textContent).toContain("re-check");
      expect(history.textContent).not.toContain("the fault cleared");
      expect(within(history).queryByText(/^Round/)).toBeNull();
    });

    it("has no history for a round with one proposal", () => {
      const { container } = panel({ plans: [plan({ round: 1 })] });
      expect(container.querySelector("details")).toBeNull();
    });
  });

  it("notes that Planning stopped after the event's max_rounds", () => {
    panel({ plans: [plan({ round: 1 }), plan({ round: 2 }), plan({ round: 3 })], exhausted: true, maxRounds: 3 });
    expect(screen.getByText(/Decision agent stopped after 3 rounds/)).toBeTruthy();
  });

  it("uses whatever max_rounds the service sends", () => {
    panel({ plans: [plan({ round: 1 })], exhausted: true, maxRounds: 5 });
    expect(screen.getByText(/Decision agent stopped after 5 rounds/)).toBeTruthy();
  });

  it("does not make up a number when the event has no max_rounds", () => {
    panel({ plans: [plan({ round: 1 })], exhausted: true });
    expect(screen.getByText(/Decision agent stopped after its last round/)).toBeTruthy();
  });

  it("does not say it stopped otherwise", () => {
    panel({ plans: [plan({ round: 1 })] });
    expect(screen.queryByText(/stopped after/)).toBeNull();
  });
});
