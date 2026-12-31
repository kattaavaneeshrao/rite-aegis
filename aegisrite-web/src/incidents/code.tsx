/* The Code section of the incident page (SDLC integration): once Planning says a fault needs a change to the product's
   code, a person approves the code fix; the SDLC service then writes a test and the change, checks it, and opens a merge
   request. This shows where that stands: the status and round, the v5 steps, the pull request (a link to GitHub, where the
   review is the only merge gate), the diff, the tests and findings,
   the question it may be waiting on, and the step log, with the few things a person can do (approve or reject the fix,
   answer, ask for changes, cancel, confirm an environment issue is fixed). Every part reads its own endpoint, so one failure shows in its part. */

import { useEffect, useState, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { useQuery, type UseQueryResult } from "@tanstack/react-query";
import { ApiError } from "../api/client";
import { fetchTimeline } from "../api/incidents";
import {
  answerCodeQuestion,
  ANSWER_MAX,
  approveCodeFix,
  cancelCode,
  CHANGES_MAX,
  confirmEnvironmentResolved,
  fetchCodeDiff,
  fetchCodeFindings,
  fetchCodeQuestions,
  fetchCodeSteps,
  fetchCodeWork,
  NOTE_MAX,
  rejectCodeFix,
  requestCodeChanges,
} from "../api/sdlc";
import type { CodeFinding, CodeWatch, CodeFindingSeverity, CodeQuestion, CodeStep, CodeWork, CodeWorkStatus, Incident } from "../api/types";
import { codeRepositoryPath } from "../settings/CodeRepository";
import { useSession } from "../session";
import { Chip, Failed, Icon, Loading, rel, stamp, type Tone } from "../ui/kit";
import { useOverlays } from "../ui/overlays";
import { appDownNote, BRANCH_NOTE, flowProgress, reproducedOnOf, type FlowState } from "./codeFlow";
import { DiffViewer } from "./diff";
import { Thumbs } from "./thumbs";
import { CODE_ENDED, CODE_STATUS_LABELS } from "./wording";
import { useRefreshIncident } from "./parts";
import { RevertPrButton } from "./RevertPrButton";

/** How often the code fix is read again while it runs; it stops once the work has ended. */
export const CODE_POLL_MS = 5_000;
const POLL_MS = CODE_POLL_MS;

const STATUS_TONE: Partial<Record<CodeWorkStatus, Tone>> = {
  DONE: "ok",
  MERGED: "ok",
  DEPLOYING: "ok",
  POST_QA: "ok",
  RESOLVED: "ok",
  ENVIRONMENT_ISSUE: "warn",
  NOT_REPRODUCIBLE: "neutral",
  FAILED: "bad",
  REJECTED: "bad",
  NEEDS_INFO: "warn",
  CLOSED: "neutral",
  CANCELLED: "neutral",
};

const STAGE_LABELS: Record<string, string> = {
  planner: "Planner",
  qa: "QA test writer",
  coder: "Coder",
  tester: "Tests",
  scanner: "Scanner",
  reviewer: "Reviewer",
  publisher: "Publisher",
};
const stageLabel = (stage: string) => STAGE_LABELS[stage] ?? stage.replace(/_/g, " ");

/** What a status means for the person looking at it. */
const STATUS_NOTE: Partial<Record<CodeWorkStatus, [string, "ok" | "warn" | "bad" | ""]>> = {
  ACCEPTED: ["The SDLC service accepted the fix. It starts when a work slot is free.", ""],
  PRE_QA: ["Pre QA is trying to reproduce the problem on the product before any code is written.", ""],
  DONE: ["The checks passed on the pull request. It is reviewed and merged on GitHub; Aegis does not approve the merge. Ask for changes below if it needs more work.", "ok"],
  MERGED: ["The pull request was merged on GitHub. The deploy check and Post QA come next.", "ok"],
  DEPLOYING: ["The fix is merged. Aegis is waiting for it to be deployed.", "ok"],
  POST_QA: ["Post QA is checking that the fix works on the deployed app.", "ok"],
  RESOLVED: ["Post QA verified the fix on the deployed app. The 7-day watch follows.", "ok"],
  CLOSED: ["The merge request was closed without merging. The incident goes back to Decision.", "warn"],
  FAILED: ["The code fix ended without a merge request to merge. The step log says why; the incident can go back to Decision.", "bad"],
  CANCELLED: ["The code fix was cancelled. Nothing more runs for it.", ""],
  REJECTED: ["The SDLC service refused the code fix at intake, so no work was done. The timeline says why.", "bad"],
};

const SEVERITY_TONE: Record<CodeFindingSeverity, Tone> = { blocker: "bad", major: "warn", minor: "neutral", info: "info" };
const SEVERITY_ORDER: CodeFindingSeverity[] = ["blocker", "major", "minor", "info"];

const FLOW_MARK: Record<FlowState, string> = { done: "done", current: "now", pending: "next", ended: "ended", attention: "needs you" };
const FLOW_TONE: Record<FlowState, Tone> = { done: "ok", current: "info", pending: "neutral", ended: "bad", attention: "warn" };

/** The v5 steps of the code fix and where this work item is on them. */
export function CodeFlow({ status, stage, endReason, watch }: { status: CodeWorkStatus; stage?: string | null; endReason?: string | null; watch?: CodeWatch | null }) {
  const { steps, branch } = flowProgress(status, stage, endReason, watch?.status);
  return (
    <>
      <ol aria-label="Code fix steps" style={{ display: "flex", flexWrap: "wrap", gap: 6, listStyle: "none", padding: 0, margin: "8px 0" }}>
        {steps.map((s) => (
          <li key={s.key} data-step={s.key} data-state={s.state} aria-current={s.state === "current" || s.state === "attention" ? "step" : undefined}>
            <Chip tone={FLOW_TONE[s.state]}>
              {s.label} ({FLOW_MARK[s.state]})
            </Chip>
          </li>
        ))}
      </ol>
      {branch && <p className="hint">{BRANCH_NOTE[branch]}</p>}
      {watch && status === "RESOLVED" && <WatchNote watch={watch} />}
    </>
  );
}

/** What Oversight's 7-day watch is doing or how it ended, said under the steps. */
export function WatchNote({ watch: w }: { watch: CodeWatch }) {
  const last = w.last_check;
  const sentence = last && typeof last.sentence === "string" ? last.sentence : last && typeof last.summary === "string" ? last.summary : null;
  const ago = (iso: string) => (new Date(iso).getTime() > Date.now() ? `in ${relFuture(iso)}` : rel(iso));
  let body: ReactNode;
  let tone: "ok" | "warn" | "" = "";
  if (w.status === "watching") {
    body = (
      <>
        <b>Oversight is watching the deployed fix</b> until {stamp(w.watching_until)} ({ago(w.watching_until)}). {w.checks_done} {w.checks_done === 1 ? "check" : "checks"} done
        {last ? `; last check${w.last_check_at ? ` ${rel(w.last_check_at)}` : ""}: ${sentence ?? (last.recurred ? "the error is back" : "no recurrence")}` : "; no check has run yet"}.
      </>
    );
  } else if (w.status === "closed") {
    tone = "ok";
    body = (
      <>
        <b>The watch closed with no recurrence</b> after {w.checks_done} {w.checks_done === 1 ? "check" : "checks"}
        {w.ended_at ? ` (${stamp(w.ended_at)})` : ""}. {w.knowledge_written ? "A knowledge base entry was written." : "The knowledge base entry is not written yet."}{" "}
        {w.ledger_notified ? "The SDLC ledger is closed." : "The SDLC ledger is not closed yet."}
      </>
    );
  } else {
    tone = "warn";
    body =
      w.status === "reopened" ? (
        <>
          <b>The error came back:</b> a new fix needs approval.{sentence ? ` ${sentence}` : ""}
        </>
      ) : (
        <>
          <b>The error came back again:</b> a person must look into it.{sentence ? ` ${sentence}` : ""}
        </>
      );
  }
  return (
    <div className={`banner ${tone ? `banner--${tone}` : ""}`} role="group" aria-label="7-day watch">
      <Icon name={tone === "ok" ? "check" : tone === "warn" ? "alert" : "info"} size={18} />
      <div className="banner__body">
        {body}
        {w.earlier_reopens > 0 && w.status !== "closed" ? ` Earlier watches of this incident ended with the error back (${w.earlier_reopens}).` : ""}
        {w.last_error ? <span className="muted small"> Last problem: {w.last_error}</span> : null}
      </div>
    </div>
  );
}

/** "3d", "5h", "12m": how long until a time in the future. */
function relFuture(iso: string): string {
  const s = Math.max(0, Math.round((new Date(iso).getTime() - Date.now()) / 1000));
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m`;
  if (s < 86400) return `${Math.floor(s / 3600)}h`;
  return `${Math.floor(s / 86400)}d`;
}

/** Pre QA's findings for an environment issue (from the timeline entry), and the button that confirms it is fixed. */
function EnvironmentIssue({ id, work, canConfirm }: { id: string; work: CodeWork; canConfirm: boolean }) {
  const { toast } = useOverlays();
  const refresh = useRefreshIncident();
  const timeline = useQuery({ queryKey: ["incident", id, "timeline"], queryFn: () => fetchTimeline(id) });
  const [note, setNote] = useState("");
  const [sending, setSending] = useState(false);
  const entry = (timeline.data ?? []).filter((e) => e.type.toUpperCase() === "CODE_FIX_ENVIRONMENT_ISSUE").at(-1);
  const field = (k: string) => {
    const v = entry?.data?.[k] ?? work.summary?.[k];
    return typeof v === "string" && v.trim() ? v : null;
  };
  const [summary, suggested, evidence] = [field("summary"), field("suggested_fix"), field("evidence")];
  const downNote = appDownNote(entry?.data?.reproduced_on);
  const down = entry?.data?.app_down && typeof entry.data.app_down === "object" ? (entry.data.app_down as Record<string, unknown>) : null;
  const commit = typeof down?.deployed_commit === "string" && down.deployed_commit ? down.deployed_commit : null;
  const causes = Array.isArray(down?.likely_causes) ? (down.likely_causes as unknown[]).filter((c): c is string => typeof c === "string" && c !== "") : [];
  const confirm = async () => {
    setSending(true);
    try {
      await confirmEnvironmentResolved(id, note);
      toast("Confirmed: the environment problem is marked fixed and the code fix is closed.", "ok");
      setNote("");
    } catch (err) {
      say(err, toast);
    } finally {
      setSending(false);
      refresh(id);
    }
  };
  return (
    <div className="inset stack" role="group" aria-label="Environment issue">
      <b>What Pre QA found</b>
      {timeline.isError && <Failed what="Pre QA's findings" error={timeline.error} />}
      {downNote && (
        <p className="small" data-testid="app-down-found">
          {downNote}
          {commit ? ` The version tried was ${commit}.` : ""}
        </p>
      )}
      {causes.length > 0 && (
        <div className="small">
          <b>Likely causes, from the log lines:</b>
          <ul>
            {causes.map((c) => (
              <li key={c}>{c}</li>
            ))}
          </ul>
        </div>
      )}
      {summary && <p className="small">{summary}</p>}
      {suggested && (
        <p className="small">
          <b>Suggested fix:</b> {suggested}
        </p>
      )}
      {evidence && (
        <details>
          <summary className="small" style={{ cursor: "pointer", color: "var(--brand)" }}>
            Evidence
          </summary>
          <pre className="code">{evidence}</pre>
        </details>
      )}
      {!summary && !suggested && !evidence && !timeline.isError && <p className="muted small">Pre QA's summary is loading or was not recorded.</p>}
      {canConfirm ? (
        <>
          <label className="field">
            <span className="field__label">Note (optional)</span>
            <textarea className="ctl" rows={2} maxLength={NOTE_MAX} value={note} onChange={(e) => setNote(e.target.value)} />
          </label>
          <div className="row">
            <span className="spacer" />
            <button className="btn btn--primary" onClick={() => void confirm()} disabled={sending}>
              <Icon name="check" /> {sending ? "Confirming…" : "Confirm resolved"}
            </button>
          </div>
        </>
      ) : (
        <p className="hint">Your role doesn't confirm environment fixes.</p>
      )}
    </div>
  );
}

/** A part that reads its own endpoint: its failure and loading are said in its place. */
function Part<T>({ q, what, children }: { q: UseQueryResult<T>; what: string; children: (data: T) => ReactNode }) {
  if (q.isError) return <Failed what={what} error={q.error} />;
  if (q.data === undefined) return <Loading what={what} />;
  return <>{children(q.data)}</>;
}

/** A change is refused for a reason a person can act on (409): say it as information, not as an error. */
function say(err: unknown, toast: (text: ReactNode, tone?: "ok" | "bad" | "info" | "warn") => void) {
  if (err instanceof ApiError && err.status === 409) {
    const by = err.details?.decided_by;
    toast(err.code === "ALREADY_DECIDED" ? `It was already decided${typeof by === "string" && by ? `: ${by}` : ""}.` : err.message, "info");
  } else toast(err instanceof Error ? err.message : String(err), "bad");
}

const isActive = (w: CodeWork | null | undefined) => !!w && !CODE_ENDED.includes(w.status);

/** What the Code section needs of an incident; product and environment let it point at the repository setting. */
type CodeIncident = Pick<Incident, "id" | "status"> & Partial<Pick<Incident, "product" | "environment">>;

/** The Code section: nothing but a note until a code fix is approved and sent. */
export function CodePanel({ i }: { i: CodeIncident }) {
  const work = useQuery({
    queryKey: ["incident", i.id, "code"],
    queryFn: () => fetchCodeWork(i.id),
    // Look again while the work runs, and, for an incident waiting for a code fix, until someone approves it.
    refetchInterval: (query) => {
      const w = query.state.data;
      if (w === undefined) return false;
      return w === null ? (i.status === "AWAITING_CODE_FIX" ? POLL_MS : false) : isActive(w) ? POLL_MS : false;
    },
  });
  const head = (
    <h2>
      <Icon name="wrench" /> Code fix
    </h2>
  );
  if (work.isError)
    return (
      <section className="panel" aria-label="Code">
        <div className="panel__head">{head}</div>
        <Failed what="the code fix" error={work.error} />
      </section>
    );
  if (work.data === undefined)
    return (
      <section className="panel" aria-label="Code">
        <div className="panel__head">{head}</div>
        <Loading what="the code fix" />
      </section>
    );
  if (work.data === null) return <NoCodeFix i={i} head={head} />;
  // Seen live: after a code fix failed, Planning asked for a new one (the incident waits again), but the panel kept
  // showing the ended fix with no Approve button, so nobody could approve the new one from the console.
  if (i.status === "AWAITING_CODE_FIX" && !isActive(work.data))
    return (
      <>
        <NoCodeFix i={i} head={head} previous={work.data} />
        <CodeWorkView
          id={i.id}
          work={work.data}
          head={
            <h2>
              <Icon name="wrench" /> Previous code fix
            </h2>
          }
        />
      </>
    );
  return <CodeWorkView id={i.id} work={work.data} head={head} />;
}

/** No code fix was sent yet. While the incident waits for one, a person approves or rejects it here. */
function NoCodeFix({ i, head, previous }: { i: CodeIncident; head: ReactNode; previous?: CodeWork }) {
  const { can, withFreshSignIn } = useSession();
  const { ask, toast } = useOverlays();
  const refresh = useRefreshIncident();
  const waiting = i.status === "AWAITING_CODE_FIX";
  const [busy, setBusy] = useState(false);
  // The service refused because no code repository is set for this application and environment.
  const [noRepository, setNoRepository] = useState(false);

  const decide = async (approve: boolean) => {
    const reason = await ask({
      title: approve ? "Approve this code fix?" : "Reject this code fix?",
      body: approve
        ? "Aegis sends the fix to the SDLC service. It writes a test and the change, checks them, and opens a merge request; a person still reviews and merges it. You can't approve a fix you asked for, and it needs a recent sign-in."
        : "Nothing is sent to the SDLC service. The incident stays with the people who handle it.",
      reason: "Reason",
      ok: approve ? "Approve" : "Reject",
      tone: approve ? "primary" : "bad",
    });
    if (reason === null) return;
    setBusy(true);
    try {
      await withFreshSignIn(() => (approve ? approveCodeFix(i.id, reason) : rejectCodeFix(i.id, reason)));
      toast(approve ? "Approved: the code fix is sent to the SDLC service." : "Rejected: nothing is sent.", approve ? "ok" : "info");
    } catch (err) {
      if (err instanceof ApiError && err.code === "NO_REPOSITORY") setNoRepository(true);
      else say(err, toast);
    } finally {
      setBusy(false);
      refresh(i.id);
    }
  };

  return (
    <section className={`panel ${waiting ? "panel--flag-warn" : ""}`} aria-label="Code">
      <div className="panel__head">
        {head}
        {waiting && <Chip tone="warn">Waiting for a decision</Chip>}
      </div>
      <p className="muted">
        {previous
          ? `The last code fix ended (${(CODE_STATUS_LABELS[previous.status] ?? previous.status).toLowerCase()}); a new one is asked for.`
          : "No code fix requested yet."}
      </p>
      {waiting && (
        <>
          <div className="banner banner--warn">
            <Icon name="alert" size={18} />
            <div className="banner__body">
              Aegis decided that this fault needs a change to the product's code. Approve it to hand the fix to the SDLC service; it
              opens a merge request that a person reviews and merges. Reject it to leave the fault with the people.
            </div>
          </div>
          {noRepository && (
            <div className="banner banner--warn" role="alert">
              <Icon name="alert" size={18} />
              <div className="banner__body">
                This application has no code repository set for {i.environment ?? "this environment"}, so the fix can't be sent yet. Nothing was
                approved.{" "}
                {i.product && i.environment ? (
                  <Link to={codeRepositoryPath(i.product, i.environment)}>Set the code repository</Link>
                ) : (
                  "An Admin sets it under Apps, in the environment's Code repository section."
                )}{" "}
                Then approve again.
              </div>
            </div>
          )}
          {can.approve ? (
            <div className="row">
              <span className="spacer" />
              <button className="btn btn--bad" onClick={() => void decide(false)} disabled={busy}>
                <Icon name="x" /> Reject code fix
              </button>
              <button className="btn btn--primary" onClick={() => void decide(true)} disabled={busy}>
                <Icon name="check" /> Approve code fix
              </button>
            </div>
          ) : (
            <p className="hint">Your role doesn't approve code fixes.</p>
          )}
        </>
      )}
    </section>
  );
}

/** The pull request's head commit, when the service said it (the change summary) or the watch recorded the merge. */
export function headShaOf(work: Pick<CodeWork, "summary" | "watch">): string | null {
  const v = [work.summary?.head_sha, work.summary?.commit_sha, work.watch?.merge_sha].find((x) => typeof x === "string" && x);
  return (v as string | undefined) ?? null;
}

function CodeWorkView({ id, work, head }: { id: string; work: CodeWork; head: ReactNode }) {
  const { can } = useSession();
  const { ask, toast } = useOverlays();
  const refresh = useRefreshIncident();
  const active = isActive(work);
  const poll = active ? POLL_MS : false;
  const key = (part: string) => ["incident", id, part];
  const steps = useQuery({ queryKey: key("code-steps"), queryFn: () => fetchCodeSteps(id), refetchInterval: poll });
  const questions = useQuery({ queryKey: key("code-questions"), queryFn: () => fetchCodeQuestions(id), refetchInterval: poll });
  const diff = useQuery({ queryKey: key("code-diff"), queryFn: () => fetchCodeDiff(id), refetchInterval: poll });
  const findings = useQuery({ queryKey: key("code-findings"), queryFn: () => fetchCodeFindings(id), refetchInterval: poll });
  const [changing, setChanging] = useState(false);

  const [label, tone] = [CODE_STATUS_LABELS[work.status] ?? work.status, STATUS_TONE[work.status] ?? "info"];
  const note = STATUS_NOTE[work.status];
  const open = (questions.data ?? []).filter((q) => q.answered_at === null).at(-1);
  const prUrl = work.pr_url || work.mr_url;
  const mr = prUrl && /^https?:\/\//i.test(prUrl) ? prUrl : null;
  // A pull request on a host without a web address (the service's local no-op host: local://...) is shown, never linked.
  const mrText = !mr && prUrl ? prUrl : null;
  const lastStage = (steps.data ?? []).at(-1)?.stage ?? null;
  const tests = testsFromSummary(work.summary);
  const downNote = appDownNote(reproducedOnOf(work.summary, steps.data ?? []));

  const cancel = async () => {
    const reason = await ask({
      title: "Cancel this code fix?",
      body: "The SDLC service stops work on it for good. A merge request that is already open stays on GitHub for a person to close.",
      reason: "Reason",
      ok: "Cancel code fix",
      tone: "bad",
    });
    if (reason === null) return;
    try {
      await cancelCode(id, reason);
      toast("Cancelled: nothing more runs for this code fix.", "info");
    } catch (err) {
      say(err, toast);
    } finally {
      refresh(id);
    }
  };

  return (
    <section className={`panel ${work.status === "NEEDS_INFO" || work.status === "DONE" || work.status === "ENVIRONMENT_ISSUE" ? "panel--flag-warn" : ""}`} aria-label="Code">
      <div className="panel__head">
        {head}
        <Chip tone={tone}>{label}</Chip>
        <Chip tone="info">
          Round {work.round} of {work.max_rounds}
        </Chip>
        {work.not_reproduced && <Chip tone="warn">Not reproduced</Chip>}
        <span className="panel__meta">updated {rel(work.updated_at)}</span>
      </div>
      {active && <LiveProgress work={work} steps={steps.data ?? []} />}
      {open ? (
        <QuestionBlock id={id} q={open} canAnswer={can.approve} />
      ) : (
        work.status === "NEEDS_INFO" && <p className="hint">The SDLC service is waiting for an answer; the question is loading.</p>
      )}
      <div className="row small">
        {mr ? (
          <a href={mr} target="_blank" rel="noopener noreferrer">
            View on GitHub{work.pr_number ? ` (#${work.pr_number})` : ""}
          </a>
        ) : mrText ? (
          <span className="muted">
            Merge request: <span className="mono">{mrText}</span>
          </span>
        ) : (
          <span className="muted">No merge request yet.</span>
        )}
        <span className="spacer" />
        {can.approve && work.status === "DONE" && (
          <button className="btn btn--sm" onClick={() => setChanging((v) => !v)} aria-expanded={changing}>
            <Icon name="chat" /> Request changes
          </button>
        )}
        {can.approve && active && (
          <button className="btn btn--sm btn--bad" onClick={() => void cancel()}>
            <Icon name="x" /> Cancel
          </button>
        )}
      </div>
      <CodeFlow status={work.status} stage={lastStage} endReason={work.end_reason} watch={work.watch} />
      {downNote && (
        <p className="hint" data-testid="app-down-note">
          {downNote}
        </p>
      )}
      <RevertPrButton id={id} work={work} />
      {work.status === "ENVIRONMENT_ISSUE" && <EnvironmentIssue id={id} work={work} canConfirm={can.approve} />}
      {note && (
        <div className={`banner ${note[1] ? `banner--${note[1]}` : ""}`}>
          <Icon name={note[1] === "ok" ? "check" : note[1] ? "alert" : "info"} size={18} />
          <div className="banner__body">{note[0]}</div>
        </div>
      )}
      {work.not_reproduced && (
        <div className="banner banner--warn">
          <Icon name="alert" size={18} />
          <div className="banner__body">
            <b>Not reproduced.</b> No test could reproduce the fault, so the fix has no failing test to prove it. Read the change with extra care.
          </div>
        </div>
      )}
      {changing && work.status === "DONE" && (
        <ChangesForm
          onSent={() => {
            setChanging(false);
            refresh(id);
          }}
          id={id}
        />
      )}

      <div className="sep" />
      <h3>Changes</h3>
      <Part q={diff} what="the diff">
        {(d) => <DiffViewer diff={d} prUrl={work.pr_url || work.mr_url} headSha={headShaOf(work)} summary={work.summary} />}
      </Part>
      <Thumbs incidentId={id} subject="fix" {...(work.pr_number != null ? { refId: String(work.pr_number) } : {})} />

      <div className="sep" />
      <h3>Tests and findings</h3>
      <Part q={findings} what="the findings">
        {(f) => (
          <>
            <TestsList
              files={f.test_files.length ? f.test_files : tests.files}
              summary={f.test_summary ?? tests.summary}
              notReproduced={work.not_reproduced}
            />
            <FindingsList findings={f.findings} />
            <Thumbs incidentId={id} subject="code_review" hint="Was the code review right?" {...(work.pr_number != null ? { refId: String(work.pr_number) } : {})} />
          </>
        )}
      </Part>

      <div className="sep" />
      <Part q={steps} what="the step log">
        {(s) => <StepLog steps={s} open={active} />}
      </Part>
      <Part q={questions} what="the questions">
        {(all) => <AnsweredQuestions items={all.filter((q) => q.answered_at !== null)} />}
      </Part>
    </section>
  );
}

/** The SDLC agent a work item is with: the stage of its latest step, else the one its status names. */
const STATUS_AGENT: Partial<Record<CodeWorkStatus, string>> = {
  SUBMITTING: "Aegis (sending it)",
  RECEIVED: "SDLC service (intake)",
  ACCEPTED: "SDLC service (waiting for a work slot)",
  PRE_QA: "Pre QA",
  CODING: "Coder",
  NEEDS_INFO: "SDLC service (waiting for an answer)",
  PR_OPEN: "Tests, scanners and Reviewer",
  MERGED: "Deploy check",
  DEPLOYING: "Deploy check",
  POST_QA: "Post QA",
};

/** "4m 12s", "58s", "1h 02m". */
export function clock(totalSeconds: number): string {
  const s = Math.max(0, Math.floor(totalSeconds));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ${String(s % 60).padStart(2, "0")}s`;
  return `${Math.floor(m / 60)}h ${String(m % 60).padStart(2, "0")}m`;
}

/** Which agent is active, since when, and its latest step, from the work and its steps (oldest first). */
export function liveProgress(work: Pick<CodeWork, "status" | "created_at">, steps: CodeStep[]) {
  const last = steps.at(-1);
  let from = steps.length - 1;
  while (from > 0 && steps[from - 1]!.stage === last?.stage) from -= 1;
  const agent = last ? stageLabel(last.stage) : (STATUS_AGENT[work.status] ?? CODE_STATUS_LABELS[work.status] ?? work.status);
  return { agent, since: last ? steps[from]!.at : work.created_at, startedAt: work.created_at, last: last ?? null };
}

function useNow(every: number): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), every);
    return () => clearInterval(t);
  }, [every]);
  return now;
}

/** Live progress while a code fix runs: the active agent, how long it and the whole fix have been going, and its latest step. */
export function LiveProgress({ work, steps }: { work: CodeWork; steps: CodeStep[] }) {
  const now = useNow(1_000);
  const p = liveProgress(work, steps);
  const since = (iso: string) => (now - new Date(iso).getTime()) / 1000;
  return (
    <div className="inset stack" role="group" aria-label="Live progress" data-testid="live-progress">
      <div className="row">
        <Icon name="sparkles" size={16} />
        <b>{p.agent} is working</b>
        <span className="spacer" />
        <span className="small muted">
          {clock(since(p.since))} in this step · {clock(since(p.startedAt))} in all
        </span>
      </div>
      {p.last ? (
        <p className="small" role="status" aria-live="polite">
          <b>Latest step:</b> {p.last.decision}
          {p.last.rationale ? ` (${p.last.rationale})` : ""} <span className="muted">{rel(p.last.at)}</span>
        </p>
      ) : (
        <p className="small muted">No step has been reported yet.</p>
      )}
      <p className="hint">Refreshes every {CODE_POLL_MS / 1000} seconds while it runs, and stops when it is finished.</p>
    </div>
  );
}

function ChangesForm({ id, onSent }: { id: string; onSent: () => void }) {
  const { toast } = useOverlays();
  const [text, setText] = useState("");
  const [sending, setSending] = useState(false);
  const send = async () => {
    setSending(true);
    try {
      await requestCodeChanges(id, text);
      toast("Sent: the code goes back to the SDLC service for another round.", "ok");
      onSent();
    } catch (err) {
      say(err, toast);
    } finally {
      setSending(false);
    }
  };
  return (
    <div className="inset stack">
      <label className="field">
        <span className="field__label">What should change?</span>
        <textarea className="ctl" rows={4} maxLength={CHANGES_MAX} value={text} onChange={(e) => setText(e.target.value)} />
      </label>
      <span className="hint">The comments go back to the Coder as a new round (at most 3 rounds in all).</span>
      <div className="row">
        <span className="spacer" />
        <button className="btn btn--primary" onClick={() => void send()} disabled={sending || !text.trim()}>
          <Icon name="send" /> {sending ? "Sending…" : "Send changes"}
        </button>
      </div>
    </div>
  );
}

/** The question a stage is waiting on, with the box to answer it. */
function QuestionBlock({ id, q, canAnswer }: { id: string; q: CodeQuestion; canAnswer: boolean }) {
  const { toast } = useOverlays();
  const refresh = useRefreshIncident();
  const [text, setText] = useState("");
  const [sending, setSending] = useState(false);
  const send = async () => {
    setSending(true);
    try {
      await answerCodeQuestion(id, q.id, text);
      toast("Answer sent: work goes on.", "ok");
      setText("");
    } catch (err) {
      say(err, toast);
    } finally {
      setSending(false);
      refresh(id);
    }
  };
  return (
    <div className="banner banner--warn stack" role="group" aria-label="Open question" style={{ alignItems: "stretch" }}>
      <div className="row">
        <Icon name="chat" size={18} />
        <b>The {stageLabel(q.stage)} needs an answer</b>
        <span className="spacer" />
        <span className="small">asked {rel(q.asked_at)}</span>
      </div>
      <blockquote className="quote">{q.question}</blockquote>
      {canAnswer ? (
        <>
          <label className="field">
            <span className="field__label">Your answer</span>
            <textarea className="ctl" rows={3} maxLength={ANSWER_MAX} value={text} onChange={(e) => setText(e.target.value)} />
          </label>
          <div className="row">
            <span className="spacer" />
            <button className="btn btn--primary" onClick={() => void send()} disabled={sending || !text.trim()}>
              <Icon name="send" /> {sending ? "Sending…" : "Send answer"}
            </button>
          </div>
        </>
      ) : (
        <p className="hint">Your role doesn't answer questions about code fixes.</p>
      )}
    </div>
  );
}

function AnsweredQuestions({ items }: { items: CodeQuestion[] }) {
  if (!items.length) return null;
  return (
    <details>
      <summary className="small" style={{ cursor: "pointer", color: "var(--brand)" }}>
        Questions already answered ({items.length})
      </summary>
      <ol className="ord">
        {items.map((q) => (
          <li key={q.id}>
            <div>
              <span className="small">
                {stageLabel(q.stage)} · round {q.round}
              </span>
              <blockquote className="quote">{q.question}</blockquote>
              <p className="small">
                <b>{q.answered_by ?? "Someone"}:</b> {q.answer}
              </p>
            </div>
          </li>
        ))}
      </ol>
    </details>
  );
}

/**
 * The tests QA added, from the change summary of `done` and `merged` (`test_files`, `red_evidence`). The findings
 * endpoint is a plain list of findings (API-v2.md), so the test files come from here.
 */
export function testsFromSummary(summary: Record<string, unknown> | null | undefined): { files: string[]; summary: string | null } {
  const raw = summary?.test_files;
  const files = Array.isArray(raw) ? raw.filter((f): f is string => typeof f === "string") : [];
  const red = typeof summary?.red_evidence === "string" && summary.red_evidence.trim() !== "";
  return { files, summary: files.length && red ? "It failed on the code before the fix, and passes with it." : null };
}

function TestsList({ files, summary, notReproduced }: { files: string[]; summary: string | null; notReproduced: boolean }) {
  return (
    <div>
      <span className="k">Tests added</span>
      {files.length ? (
        <ul className="bul small mono">
          {files.map((f) => (
            <li key={f}>{f}</li>
          ))}
        </ul>
      ) : (
        <p className="muted small">{notReproduced ? "None: no test could reproduce the fault." : "No tests recorded yet."}</p>
      )}
      {summary && <p className="small">{summary}</p>}
    </div>
  );
}

function FindingsList({ findings }: { findings: CodeFinding[] }) {
  if (!findings.length) return <p className="muted small">No findings from the scanners or the Reviewer.</p>;
  const sorted = [...findings].sort((a, b) => SEVERITY_ORDER.indexOf(a.severity) - SEVERITY_ORDER.indexOf(b.severity));
  return (
    <div>
      <span className="k">Findings ({findings.length})</span>
      <div className="tbl-wrap">
        <table className="tbl">
          <thead>
            <tr>
              <th scope="col">Severity</th>
              <th scope="col">Found by</th>
              <th scope="col">Where</th>
              <th scope="col">What</th>
            </tr>
          </thead>
          <tbody>
            {sorted.map((f, n) => (
              <tr key={`${f.source}-${f.path}-${f.line}-${n}`}>
                <td>
                  <Chip tone={SEVERITY_TONE[f.severity]}>{f.severity}</Chip>
                </td>
                <td className="small">{f.source}</td>
                <td className="mono small">{f.path ? `${f.path}${f.line ? `:${f.line}` : ""}` : "n/a"}</td>
                <td className="small">{f.message}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

function StepLog({ steps, open }: { steps: CodeStep[]; open: boolean }) {
  if (!steps.length) return <p className="muted small">No steps recorded yet.</p>;
  return (
    <details open={open}>
      <summary className="small" style={{ cursor: "pointer", color: "var(--brand)" }}>
        Step log ({steps.length})
      </summary>
      <div className="tbl-wrap">
        <table className="tbl">
          <thead>
            <tr>
              <th scope="col">When</th>
              <th scope="col">Stage</th>
              <th scope="col">Decision</th>
              <th scope="col">Why</th>
            </tr>
          </thead>
          <tbody>
            {steps.map((s) => (
              <tr key={s.id}>
                <td className="mono small">{stamp(s.at)}</td>
                <td>
                  <b>{stageLabel(s.stage)}</b>
                  <span className="sub">
                    round {s.round} · {s.kind.replace(/_/g, " ")}
                  </span>
                </td>
                <td className="small">{s.decision}</td>
                <td className="small">
                  {s.rationale}
                  {(Object.keys(s.input ?? {}).length > 0 || Object.keys(s.output ?? {}).length > 0) && (
                    <details>
                      <summary className="hint" style={{ cursor: "pointer" }}>
                        Input and output
                      </summary>
                      <pre className="code">{JSON.stringify({ input: s.input, output: s.output }, null, 2)}</pre>
                    </details>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </details>
  );
}
