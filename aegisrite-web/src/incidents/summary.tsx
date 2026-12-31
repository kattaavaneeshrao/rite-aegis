/* The summary card at the top of an incident: what happened, what Aegis did, what happens next and what needs you,
   with one primary button. `buildSummary` is plain data in, plain data out, so each state has a test; the card only
   draws it. The words follow the page's vocabulary: Detection, Diagnosis, Decision, Fix (a runbook action or a code
   fix), Verification, Watch. */

import type { ActionRun, CodeWork, Incident, Plan, Solution } from "../api/types";
import { Icon } from "../ui/kit";
import { CODE_ENDED, CODE_STATUS_LABELS, componentDown } from "./wording";

export type IncidentTab = "overview" | "evidence" | "fix" | "timeline" | "audit";
export const INCIDENT_TABS: { id: IncidentTab; label: string }[] = [
  { id: "overview", label: "Overview" },
  { id: "evidence", label: "Evidence" },
  { id: "fix", label: "Fix" },
  { id: "timeline", label: "Timeline" },
  { id: "audit", label: "Audit" },
];

/** A `?tab=` value as a tab; anything else is the Overview. */
export const tabOf = (value: string | null): IncidentTab => INCIDENT_TABS.find((t) => t.id === value)?.id ?? "overview";

export type Primary =
  | { kind: "tab"; label: string; tab: IncidentTab }
  | { kind: "link"; label: string; href: string }
  | { kind: "ask_code_fix"; label: string }
  | { kind: "none"; label: string };

export interface Summary {
  happened: string;
  did: string;
  /** The pull request, when there is one, shown next to what Aegis did. */
  pr: { href: string; label: string } | null;
  next: string;
  needs: string;
  primary: Primary;
  /** A sentence about why nothing ran, for an incident that was logged only. */
  loggedOnly: string | null;
}

export interface SummaryInput {
  incident: Incident;
  solution: Solution | null | undefined;
  plans: Plan[];
  runs: ActionRun[];
  work: CodeWork | null | undefined;
  can: { approve: boolean; manage: boolean };
  actionName?: (code: string) => string;
}

const sentence = (s: string) => s.trim().replace(/\s+/g, " ");
const first = (s: string, max = 220) => {
  const t = sentence(s);
  return t.length <= max ? t : `${t.slice(0, max - 1).trimEnd()}…`;
};

/** The link of a pull request, only when it is a web address (the service's no-op host is shown, not linked). */
export function prLink(work: CodeWork | null | undefined): { href: string; label: string } | null {
  const url = work?.pr_url || work?.mr_url;
  if (!url || !/^https?:\/\//i.test(url)) return null;
  return { href: url, label: `Pull request${work?.pr_number ? ` #${work.pr_number}` : ""}` };
}

const MERGED_ON: string[] = ["MERGED", "DEPLOYING", "POST_QA", "RESOLVED"];

/** How far a code fix got, in one phrase: "pull request #7 opened, merged, deployed, verified". */
export function codeFixProgress(work: CodeWork): string {
  const pr = work.pr_url || work.mr_url || work.pr_number != null;
  const steps: string[] = [];
  if (pr || MERGED_ON.includes(work.status) || work.status === "DONE") steps.push(`pull request${work.pr_number ? ` #${work.pr_number}` : ""} opened`);
  if (MERGED_ON.includes(work.status)) steps.push("merged");
  if (["POST_QA", "RESOLVED"].includes(work.status)) steps.push("deployed");
  if (work.status === "RESOLVED") steps.push("verified");
  if (steps.length) return steps.join(", ");
  return (CODE_STATUS_LABELS[work.status] ?? work.status).toLowerCase();
}

/** The Decision's sentence when a code change was the answer (it replaces "No automatic action: investigation only"). */
export function codeFixDecision(work: CodeWork | null | undefined, plans: Plan[]): string | null {
  if (work) return `No automatic runbook action - a code change was needed (code fix approved by ${work.approval.approver})`;
  if (plans.some((p) => p.plan_kind === "code_change_needed")) return "No automatic runbook action - a code change is needed (the code fix waits for someone to approve it)";
  return null;
}

const active = (w: CodeWork) => !CODE_ENDED.includes(w.status);

export function buildSummary(x: SummaryInput): Summary {
  const { incident: i, solution, work, runs, can } = x;
  const happened = first(solution?.cause || i.summary);
  const base = { happened, pr: prLink(work), loggedOnly: null as string | null };
  const none = (label = "Nothing needed from you"): Primary => ({ kind: "none", label });
  const toFix = (label: string): Primary => (can.approve ? { kind: "tab", label, tab: "fix" } : none("Waiting for an approver"));

  // A code fix, started or ended, is the most specific thing to say.
  if (work) {
    const progress = codeFixProgress(work);
    const approvedBy = work.approval.approver;
    const did = `A code fix was approved by ${approvedBy} and handed to the SDLC service: ${progress}.`;
    if (work.status === "NEEDS_INFO")
      return {
        ...base,
        did,
        next: "Work goes on as soon as the question is answered.",
        needs: `The SDLC service asked a question${work.open_question?.question ? `: ${first(work.open_question.question, 140)}` : "."}`,
        primary: toFix("Answer the question"),
      };
    if (work.status === "ENVIRONMENT_ISSUE")
      return {
        ...base,
        did,
        next: "Once the environment problem is fixed, the code fix is closed.",
        needs: "Pre QA found a problem with the environment that a person must fix.",
        primary: toFix("Confirm it is fixed"),
      };
    if (work.status === "DONE")
      return {
        ...base,
        did,
        next: "After the merge, Aegis checks the deploy and Post QA verifies the fix.",
        needs: "The pull request is ready for review and merging on GitHub.",
        primary: base.pr ? { kind: "link", label: "View the pull request", href: base.pr.href } : toFix("Open the code fix"),
      };
    if (["FAILED", "SUBMIT_FAILED", "REJECTED", "CLOSED", "CANCELLED", "NOT_REPRODUCIBLE"].includes(work.status))
      return {
        ...base,
        did: `A code fix was approved by ${approvedBy}, but it ended: ${(CODE_STATUS_LABELS[work.status] ?? work.status).toLowerCase()}.`,
        next: "The incident goes back to the Decision.",
        needs: "A person looks at why it ended and decides what to do.",
        primary: toFix("See what happened"),
      };
    if (work.status === "RESOLVED")
      return {
        ...base,
        did,
        next: work.watch?.status === "closed" ? "The Watch finished with no recurrence." : "Oversight watches the fix for 7 days and reopens the incident if the error returns.",
        needs: "Nothing needed from you.",
        primary: base.pr ? { kind: "link", label: "View the pull request", href: base.pr.href } : none(),
      };
    if (active(work))
      return {
        ...base,
        did,
        next: "The SDLC service keeps working; this page refreshes every few seconds.",
        needs: "Nothing needed from you.",
        primary: base.pr ? { kind: "link", label: "View the pull request", href: base.pr.href } : none(),
      };
  }

  const down = componentDown(i);
  if (down && i.status === "OPEN" && i.outcome === "no_automatic_action")
    return {
      ...base,
      did: `${down.name} stopped answering its probe, and Aegis takes no automatic action on it.`,
      next: "This incident closes by itself when the component answers again.",
      needs: "A person needs to look.",
      primary: none("Waiting for the component"),
    };

  switch (i.status) {
    case "SUSPECTED":
      return {
        ...base,
        did: "Detection found something, but with low confidence, so nothing was started.",
        next: "Nothing runs until someone confirms this is a real fault.",
        needs: "Confirm or dismiss this incident.",
        primary: can.manage ? { kind: "tab", label: "Confirm or dismiss", tab: "overview" } : none("Waiting for an operator"),
      };
    case "AWAITING_APPROVAL":
      return {
        ...base,
        did: "Diagnosis explained the fault and the Decision proposed a fix.",
        next: "If it is approved, the fix runs and Verification checks that it held.",
        needs: "A person must approve or reject the proposed fix.",
        primary: toFix("Review and approve the fix"),
      };
    case "AWAITING_CODE_FIX":
      return {
        ...base,
        did: "Diagnosis found the cause in the product's code, so no runbook action fits.",
        next: "If a code fix is approved, the SDLC service writes a test and the change and opens a pull request.",
        needs: "A person must approve or reject a code fix.",
        primary: toFix("Review and approve the code fix"),
      };
    case "LOGGED_ONLY": {
      const why = i.logged_only_reason || "Aegis logged it without proposing a fix.";
      return {
        ...base,
        loggedOnly: why,
        did: "Diagnosis ran, but no fix was proposed, so the incident was logged only.",
        next: "Nothing runs unless a person asks for a code fix, does it by hand or closes it.",
        needs: "Decide whether this needs a code fix.",
        primary: can.approve ? { kind: "ask_code_fix", label: "Ask for a code fix anyway" } : none("Waiting for an approver"),
      };
    }
    case "HELD":
      return { ...base, did: "The Decision held this incident.", next: "It continues when the hold is released.", needs: "Check why it is held (see the Decision).", primary: none("Nothing needed yet") };
    case "EXECUTING":
    case "HEALING":
    case "VERIFYING": {
      const run = runs.at(-1);
      const name = run ? `${run.action_code}${x.actionName ? ` ${x.actionName(run.action_code)}` : ""}` : "the fix";
      return {
        ...base,
        did: i.status === "VERIFYING" ? `Ran ${name}; the product reported success.` : `Running ${name}.`,
        next: "Verification checks over a quiet window that the fault is gone, then the incident is resolved.",
        needs: "Nothing needed from you.",
        primary: none(),
      };
    }
    case "RESOLVED":
    case "CLOSED": {
      const run = runs.at(-1);
      const how = run ? `Ran ${run.action_code}${x.actionName ? ` ${x.actionName(run.action_code)}` : ""} (${run.status}).` : "No runbook action ran.";
      return {
        ...base,
        did: i.close_reason === "manual_fix" ? "A person fixed it by hand." : how,
        next: "Nothing more runs for this incident; the record is kept.",
        needs: "Nothing needed from you.",
        primary: none(),
      };
    }
    default:
      return {
        ...base,
        did: solution ? "Diagnosis explained the fault." : "Detection raised the incident; Diagnosis is looking into it.",
        next: "The Decision follows.",
        needs: "Nothing needed from you.",
        primary: none(),
      };
  }
}

/** The summary card: four short blocks and one button. The caller says what each kind of button does. */
export function SummaryCard({ s, onTab, onAsk, busy }: { s: Summary; onTab: (tab: IncidentTab) => void; onAsk: () => void; busy?: boolean }) {
  const p = s.primary;
  const button =
    p.kind === "tab" ? (
      <button className="btn btn--primary" onClick={() => onTab(p.tab)}>
        {p.label}
      </button>
    ) : p.kind === "link" ? (
      <a className="btn btn--primary" href={p.href} target="_blank" rel="noopener noreferrer">
        {p.label}
      </a>
    ) : p.kind === "ask_code_fix" ? (
      <button className="btn btn--primary" onClick={onAsk} disabled={busy}>
        {p.label}
      </button>
    ) : (
      <button className="btn" disabled>
        {p.label}
      </button>
    );
  return (
    <section className="panel summary" aria-label="Summary">
      <dl className="facts">
        <div>
          <dt>What happened</dt>
          <dd>{s.happened}</dd>
        </div>
        <div>
          <dt>What Aegis did</dt>
          <dd>
            {s.did}{" "}
            {s.pr && (
              <a href={s.pr.href} target="_blank" rel="noopener noreferrer">
                {s.pr.label}
              </a>
            )}
          </dd>
        </div>
        <div>
          <dt>What happens next</dt>
          <dd>{s.next}</dd>
        </div>
        <div>
          <dt>What needs you</dt>
          <dd>{s.needs}</dd>
        </div>
      </dl>
      {s.loggedOnly && (
        <p className="small muted">
          <Icon name="info" size={14} /> Why it was logged only: {s.loggedOnly}
        </p>
      )}
      <div className="row">
        <span className="spacer" />
        {button}
      </div>
    </section>
  );
}
