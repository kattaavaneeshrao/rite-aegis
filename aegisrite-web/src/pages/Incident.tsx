/* The incident page (the prototype's incidentPage): what was found, what Aegis suggests and decided, what ran, and
   the record. Each panel reads its own endpoint, so one failure shows in its panel and the rest still work. */

import { useEffect, useRef, useState, type ReactNode } from "react";
import { Link, useParams, useSearchParams } from "react-router-dom";
import { useQuery, useQueryClient, type UseQueryResult } from "@tanstack/react-query";
import { AGENT_NAMES } from "../agents";
import {
  categorise,
  closeIncident,
  doItMyself,
  doneByHand,
  fetchChat,
  fetchDecisions,
  fetchFeedback,
  fetchIncident,
  fetchIncidentApprovals,
  fetchIncidentAudit,
  fetchPlans,
  fetchResolution,
  fetchRuns,
  fetchSimilar,
  fetchSolution,
  fetchTimeline,
  giveFeedback,
  proposePlan,
  repropose,
  sendChat,
} from "../api/incidents";
import { useKillswitch } from "../api/queries";
import { fetchCodeWork, requestCodeFix } from "../api/sdlc";
import type { ActionRun, Approval, CodeWork, EvidenceLine, FeedbackVerdict, Incident, IncidentEvent, Plan, ResolutionCategory, Solution, SolutionFeedback } from "../api/types";
import { CodePanel, CODE_POLL_MS } from "../incidents/code";
import { AuditEntries, ChainCheck } from "../incidents/auditTrail";
import { ClassificationWhy, ConfidenceChip, DecisionWhy, DiagnosisWhy, Why } from "../incidents/confidence";
import { Thumbs } from "../incidents/thumbs";
import { TimelineList } from "../incidents/timeline";
import { buildSummary, codeFixDecision, codeFixProgress, INCIDENT_TABS, prLink, SummaryCard, tabOf, type IncidentTab } from "../incidents/summary";
import { DiagnosisScope, PlanningPanel } from "../incidents/planning";
import { ApprovalCard, SuspectedPanel, useActionNames, useRefreshIncident } from "../incidents/parts";
import { OversightLine } from "../incidents/oversight";
import { UsageCard } from "../incidents/usage";
import { VerifyPanel } from "../incidents/verify";
import { ACTION_STATUS_LABELS, CODE_ENDED, CODE_STATUS_LABELS, CATEGORY_LABELS, CATEGORY_OPTIONS, componentDown, decisionSentence, decisionWhy, faultLabel, givenReason, incidentTitle, isCodeEvent, isUnknownFault, refusalSentence, ruleAndEntity, toolLabel } from "../incidents/wording";
import { useSession } from "../session";
import { Chip, dur, EmptyState, Failed, Icon, isOpen, Loading, Prio, rel, Since, stamp, StateChip, TierChip, type Tone } from "../ui/kit";
import { useOverlays } from "../ui/overlays";

function Part<T>({ q, what, children }: { q: UseQueryResult<T>; what: string; children: (data: T) => ReactNode }) {
  if (q.isError) return <Failed what={what} error={q.error} />;
  if (q.data === undefined) return <Loading what={what} />;
  return <>{children(q.data)}</>;
}

type Stage = { l: string; st: "done" | "running" | "pending" | "skipped" | "failed"; n: string };

export function stages(i: Incident): Stage[] {
  const s: Stage[] = ["Detection", "Diagnosis", "Decision", "Fix", "Verification", "Watch"].map((l, k) => ({ l, st: k < 2 ? "done" : "pending", n: "" }));
  const set = (k: number, st: Stage["st"], n = "") => Object.assign(s[k]!, { st, n });
  if (i.status === "SUSPECTED") {
    set(1, "running", "waiting for a person to confirm");
    return s;
  }
  if (i.status === "RESOLVED") {
    [2, 3, 4, 5].forEach((k) => set(k, "done"));
    return s;
  }
  if (i.status === "CLOSED") {
    set(2, "skipped", i.close_reason === "manual_fix" ? "done by hand" : "no action ran");
    set(3, "skipped");
    set(4, "skipped");
    set(5, "done", (i.close_reason ?? "").replace(/_/g, " "));
    return s;
  }
  if (i.status === "AWAITING_APPROVAL") set(2, "running", "waiting for a person");
  else if (i.status === "AWAITING_CODE_FIX") set(2, "running", "waiting for a code fix");
  else if (i.status === "HELD") set(2, "failed", "held");
  else if (i.status === "EXECUTING") {
    set(2, "done");
    set(3, "running", "calling the product");
  } else if (i.status === "VERIFYING") {
    [2, 3].forEach((k) => set(k, "done"));
    set(4, "running", "Verify is checking it held");
  } else if (i.status === "HEALING") {
    set(2, "done");
    set(3, "done");
    set(4, "running", "checking it worked");
  } else if (i.outcome === "in_hand") {
    set(2, "skipped", "taken on by hand");
    set(3, "running", "being done by hand");
  } else if (i.outcome === "rejected") set(2, "failed", "plan rejected");
  else if (["would_run", "would_request_approval"].includes(i.outcome)) set(2, "skipped", "Observe mode: nothing runs");
  else set(2, "skipped", "no automatic action");
  return s;
}

export function IncidentPage() {
  const id = useParams().id ?? "";
  const incident = useQuery({ queryKey: ["incident", id], queryFn: () => fetchIncident(id), refetchInterval: 10_000 });
  return (
    <>
      <Link to="/action" className="small">
        <Icon name="back" size={14} /> Incidents &amp; Approvals
      </Link>
      {incident.isError ? (
        <div style={{ marginTop: 10 }}>
          <Failed what="the incident" error={incident.error} />
        </div>
      ) : !incident.data ? (
        <Loading what="the incident" />
      ) : (
        <IncidentBody i={incident.data} />
      )}
    </>
  );
}

function IncidentBody({ i }: { i: Incident }) {
  const { can, withFreshSignIn } = useSession();
  const { ask, toast } = useOverlays();
  const refresh = useRefreshIncident();
  const kill = useKillswitch();
  const [params, setParams] = useSearchParams();
  const tab = tabOf(params.get("tab"));
  const open = isOpen(i.status);
  const k = (part: string) => ["incident", i.id, part];
  const approvals = useQuery({ queryKey: k("approvals"), queryFn: () => fetchIncidentApprovals(i.id), refetchInterval: 10_000 });
  const latest: Approval | undefined = [...(approvals.data ?? [])].sort((a, b) => a.requested_at.localeCompare(b.requested_at)).at(-1);
  const timeline = useQuery({ queryKey: k("timeline"), queryFn: () => fetchTimeline(i.id), refetchInterval: 10_000 });
  const plans = useQuery({ queryKey: k("plans"), queryFn: () => fetchPlans(i.id), refetchInterval: 10_000 });
  const actionName = useActionNames(i.product);
  const exhausted = (timeline.data ?? []).filter((e) => e.type.toUpperCase() === "PLANNING_ROUNDS_EXHAUSTED").at(-1);
  const maxRounds = Number(exhausted?.data?.max_rounds) || null;
  // The Fix tab shows a code fix for incidents on that path: the Decision asked for a code change, or the work already started.
  const codePath = i.status === "AWAITING_CODE_FIX" || (plans.data ?? []).some((p) => p.plan_kind === "code_change_needed") || (timeline.data ?? []).some((e) => isCodeEvent(e.type));
  const work = useQuery({
    queryKey: k("code"),
    queryFn: () => fetchCodeWork(i.id),
    enabled: codePath,
    refetchInterval: (q) => (q.state.data && !CODE_ENDED.includes(q.state.data.status) ? CODE_POLL_MS : false),
  });
  const solution = useQuery({ queryKey: k("solution"), queryFn: () => fetchSolution(i.id), refetchInterval: (q) => (q.state.data ? false : 5_000) });
  const runs = useQuery({ queryKey: k("runs"), queryFn: () => fetchRuns(i.id), refetchInterval: 10_000 });
  const summary = buildSummary({
    incident: i,
    solution: solution.data,
    plans: plans.data ?? [],
    runs: runs.data ?? [],
    work: work.data,
    can,
    actionName,
  });
  const [asking, setAsking] = useState(false);

  const pick = (next: IncidentTab) => {
    const q = new URLSearchParams(params);
    q.set("tab", next);
    setParams(q, { replace: true });
  };

  const close = async () => {
    const reason = await ask({ title: "Close this incident?", body: "Nothing more runs for it; the record is kept.", reason: "Reason", ok: "Close incident", tone: "bad" });
    if (reason === null) return;
    try {
      await closeIncident(i.id, reason);
      toast(`${i.incident_key} closed.`, "ok");
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      refresh(i.id);
    }
  };

  const askForCodeFix = async () => {
    const reason = await ask({
      title: "Ask for a code fix anyway?",
      body: "The incident moves to the code-fix approval, as if the Decision had asked for one. Someone else approves it: you can't approve a fix you asked for. It needs a recent sign-in.",
      reason: "Why does this need a code fix?",
      ok: "Ask for a code fix",
    });
    if (reason === null) return;
    setAsking(true);
    try {
      await withFreshSignIn(() => requestCodeFix(i.id, reason));
      toast("Asked: the code fix now waits for approval.", "ok");
      pick("fix");
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      setAsking(false);
      refresh(i.id);
    }
  };

  const title = incidentTitle(i);
  const detected = i.detection_title ?? i.title;

  return (
    <>
      <section className="panel" style={{ marginTop: 10 }}>
        <div className="row">
          <span className="eyebrow">
            {i.incident_key} · {i.environment}
          </span>
        </div>
        <h1>{title}</h1>
        {title !== detected && <p className="hint">Detected as: {detected}</p>}
        <div className="row">
          <StateChip s={i.status} />
          <Prio p={i.priority} />
          <TierChip t={i.tier} />
          <Chip tone={componentDown(i) ? "bad" : isUnknownFault(i) ? "ai" : undefined}>{faultLabel(i)}</Chip>
          {componentDown(i) && i.outcome === "no_automatic_action" && <Chip>No automatic action - a person needs to look</Chip>}
          <span className="spacer" />
          {open && can.manage && i.status !== "EXECUTING" && (
            <button className="btn btn--sm" onClick={() => void close()}>
              <Icon name="x" /> Close incident
            </button>
          )}
        </div>
      </section>
      <div className="stack" style={{ marginTop: 16 }}>
        {kill.data?.on && open && (
          <div className="banner banner--bad">
            <Icon name="octagon" size={18} />
            <div className="banner__body">
              <b>Kill switch is on.</b> Approved actions are held until an Admin releases it. Reason: {kill.data.reason}
            </div>
          </div>
        )}
        <SummaryCard s={summary} onTab={pick} onAsk={() => void askForCodeFix()} busy={asking} />
        <div className="tabs" role="tablist" style={{ margin: 0 }}>
          {INCIDENT_TABS.map((t) => (
            <button key={t.id} role="tab" aria-selected={tab === t.id} className={`tab ${tab === t.id ? "is-on" : ""}`} onClick={() => pick(t.id)}>
              {t.label}
            </button>
          ))}
        </div>
        {tab === "overview" && (
          <>
            {i.status === "SUSPECTED" && <SuspectedPanel i={i} showIncident={false} />}
            <section className="panel">
              <dl className="facts">
                <div>
                  <dt>Application · environment</dt>
                  <dd>
                    {i.product} · {i.environment}
                  </dd>
                </div>
                <div>
                  <dt>{componentDown(i) ? "Component" : "Rule · table"}</dt>
                  <dd>{ruleAndEntity(i)}</dd>
                </div>
                <div>
                  <dt>First seen</dt>
                  <dd>{stamp(i.first_seen_at)}</dd>
                </div>
                <div>
                  <dt>Detections</dt>
                  <dd>
                    {i.detection_count} · last {rel(i.last_seen_at)}
                  </dd>
                </div>
                <div>
                  <dt>Duration</dt>
                  <dd>{dur(i.duration_seconds)}</dd>
                </div>
                {i.owner && (
                  <div>
                    <dt>Owner</dt>
                    <dd>
                      {i.owner}
                      {i.owner_contact ? ` · ${i.owner_contact}` : ""}
                    </dd>
                  </div>
                )}
              </dl>
              <div className="sep" />
              <ol className="track" aria-label="Progress" aria-live="polite">
                {stages(i).map((x) => (
                  <li key={x.l} className={x.st}>
                    <span className="mk">{x.st === "done" || x.st === "skipped" ? <Icon name="check" /> : x.st === "failed" ? <Icon name="x" /> : null}</span>
                    <b>{x.l}</b>
                    <small>{x.n || (x.st === "running" ? "in progress" : "")}</small>
                  </li>
                ))}
              </ol>
            </section>
            <SolutionPanel i={i} open={open} pending={approvals.data?.some((a) => a.state === "pending") ?? false} />
            <PlanningPanel plans={plans.data ?? []} waitingForCodeFix={i.status === "AWAITING_CODE_FIX"} exhausted={!!exhausted} maxRounds={maxRounds} name={actionName} />
            <DecisionsPanel i={i} work={work.data ?? null} plans={plans.data ?? []} />
            <VerifyPanel id={i.id} open={open} />
            <ChatPanel i={i} open={open} />
            {!open && <ResolutionPanel i={i} />}
            <UsageCard incidentId={i.id} />
          </>
        )}
        {tab === "evidence" && (
          <>
            <EvidencePanel i={i} />
            <div className="grid2">
              <DetectionPanel i={i} />
              <SimilarPanel i={i} />
            </div>
          </>
        )}
        {tab === "fix" && (
          <>
            {latest && <ApprovalCard a={latest} incident={i} showIncident={false} />}
            {codePath && <CodePanel i={i} />}
            {open && latest?.state === "rejected" && i.outcome !== "in_hand" && <RejectedPanel i={i} a={latest} />}
            <RunsPanel i={i} work={work.data ?? null} />
            {open && can.approve && !["EXECUTING", "SUSPECTED"].includes(i.status) && (
              <ManualPanel i={i} pending={latest?.state === "pending"} events={timeline.data ?? []} />
            )}
          </>
        )}
        {tab === "timeline" && (
          <section className="panel">
            <div className="panel__head">
              <h2>
                <Icon name="history" /> Timeline
              </h2>
            </div>
            <Part q={timeline} what="the timeline">{(events) => <TimelineList events={events} tone={toneOf} />}</Part>
          </section>
        )}
        {tab === "audit" && <AuditPanel i={i} />}
      </div>
    </>
  );
}

function toneOf(e: IncidentEvent): string {
  const type = e.type.toUpperCase();
  if (/FAILED|REJECTED|REFUSED/.test(type)) return "bad";
  if (/HELD|ESCALATED|EXPIRED|TIMED_OUT|CODE_CHANGE_NEEDED|NO_PLAN|ROUNDS_EXHAUSTED|VERIFY_RETRY|VERIFY_GAVE_UP|NEEDS_INFO|NOT_REPRODUCIBLE|REWORK|CANCELLED/.test(type)) return "warn";
  if (/SUCCEEDED|RESOLVED|CONFIRMED|VERIFY_PASSED|FIX_RECORD_APPROVED|MERGED|CODE_FIX_APPROVED|SDLC_DONE|CODE_DONE/.test(type)) return "ok";
  if (["SOLUTION_PROPOSED", "PLAN_PROPOSED", "DIAGNOSE_COMPLETED", "FIX_RECORD_DRAFTED"].includes(type)) return "ai";
  return "brand";
}

function DetectionPanel({ i }: { i: Incident }) {
  return (
    <section className="panel">
      <div className="panel__head">
        <h2>
          <Icon name="radar" /> Detection
        </h2>
      </div>
      <table className="kv">
        <tbody>
          <tr>
            <th scope="row">Classification</th>
            <td>
              {componentDown(i)
                ? "Unknown fault: the component stopped answering its probe"
                : isUnknownFault(i)
                  ? "Unknown fault: no known fault describes it"
                  : faultLabel(i)}{" "}
              <Why>
                <ClassificationWhy i={i} />
              </Why>
            </td>
          </tr>
          <tr>
            <th scope="row">Confidence</th>
            <td>
              {i.confidence == null ? "Not scored" : <ConfidenceChip value={i.confidence} />}{" "}
              {i.confidence != null && i.confidence < 0.75 && <Chip tone="warn">low enough to be Suspected</Chip>}
            </td>
          </tr>
          <tr>
            <th scope="row">Decided by</th>
            <td>{{ agent: AGENT_NAMES.detect, fallback: "Fallback rules", api: "A detection sent to the API" }[i.decided_by]}</td>
          </tr>
        </tbody>
      </table>
      {i.reasoning && <div className="ai-block small">{i.reasoning}</div>}
    </section>
  );
}

/** No similar incident: say why, and (for an Admin) how to fill the knowledge base so there can be some. */
function SimilarEmpty({ note }: { note?: string | null }) {
  const { can } = useSession();
  return (
    <EmptyState bare icon="history" title="No similar incidents" action={can.admin ? { label: "Backfill the knowledge base", to: "/catalog/knowledge" } : null}>
      {note ?? "No earlier incident of this rule or table."} Aegis finds look-alikes in the knowledge base of past incidents, so it has none to show until it holds some.
    </EmptyState>
  );
}

function SimilarPanel({ i }: { i: Incident }) {
  const similar = useQuery({ queryKey: ["incident", i.id, "similar"], queryFn: () => fetchSimilar(i.id) });
  return (
    <section className="panel">
      <div className="panel__head">
        <h2>
          <Icon name="history" /> Similar incidents
        </h2>
      </div>
      <Part q={similar} what="similar incidents">
        {(s) =>
          s.incidents.length ? (
            <ol className="ord">
              {s.incidents.map((x) => (
                <li key={x.ref}>
                  <div>
                    {x.incident_id ? <Link to={`/incident/${x.incident_id}`}>{x.title ?? x.ref}</Link> : <a>{x.title ?? x.ref}</a>}
                    <p className="hint">
                      Why: {x.reasons.join("; ")}
                      {x.environment ? ` · ${x.environment}` : ""}
                      {x.last_seen_at ? ` · last seen ${rel(x.last_seen_at)}` : ""}
                      {x.outcome ? ` · outcome ${x.outcome}` : ""}
                      {x.action_code ? ` · action ${x.action_code}` : ""}
                    </p>
                  </div>
                </li>
              ))}
            </ol>
          ) : (
            <SimilarEmpty note={s.note} />
          )
        }
      </Part>
    </section>
  );
}

function EvidencePanel({ i }: { i: Incident }) {
  const raw = (i.diagnostic_pack as { evidence?: unknown }).evidence;
  const lines = (Array.isArray(raw) ? raw : []) as EvidenceLine[];
  return (
    <section className="panel">
      <div className="panel__head">
        <h2>
          <Icon name="db" /> Evidence
        </h2>
        <span className="panel__meta">{lines.length} lines · redacted</span>
      </div>
      {lines.length ? (
        <ol className="log">
          {lines.map((e, n) => (
            <li key={n}>
              <span>{stamp(e.time)}</span>
              <span className={`lv-${e.level ?? ""}`}>{(e.level ?? "").toUpperCase()}</span>
              <span>{e.component}</span>
              <span>{e.line}</span>
            </li>
          ))}
        </ol>
      ) : (
        <p className="muted">No evidence lines attached.</p>
      )}
      <details>
        <summary className="small" style={{ cursor: "pointer", color: "var(--brand)" }}>
          Diagnostic pack
        </summary>
        <pre className="code" style={{ marginTop: 8 }}>
          {JSON.stringify(i.diagnostic_pack, null, 2)}
        </pre>
      </details>
    </section>
  );
}

const SOURCE: Record<string, [string, Tone]> = {
  agent: ["Diagnose agent", "ai"],
  catalog: ["Catalog workaround", "neutral"],
  unavailable: ["No known fix", "neutral"],
};

export function SolutionPanel({ i, open, pending }: { i: Incident; open: boolean; pending: boolean }) {
  const { can } = useSession();
  const { ask, toast } = useOverlays();
  const refresh = useRefreshIncident();
  const solution = useQuery({ queryKey: ["incident", i.id, "solution"], queryFn: () => fetchSolution(i.id), refetchInterval: (q) => (q.state.data ? false : 5_000) });
  const feedback = useQuery({ queryKey: ["incident", i.id, "feedback"], queryFn: () => fetchFeedback(i.id) });
  const head = (
    <h2>
      <Icon name="bulb" /> Diagnosis
    </h2>
  );
  if (solution.isError)
    return (
      <section className="panel">
        <div className="panel__head">{head}</div>
        <Failed what="the diagnosis" error={solution.error} />
      </section>
    );
  const s = solution.data;
  if (!s)
    return (
      <section className="panel">
        <div className="panel__head">{head}</div>
        <p className="muted">{i.status === "SUSPECTED" ? "Nothing is proposed until someone confirms this is a real fault." : "Being drafted…"}</p>
      </section>
    );
  const [label, tone] = SOURCE[s.source] ?? ["Diagnosis", "neutral"];

  const onFeedback = async (verdict: FeedbackVerdict) => {
    if (verdict !== "edit") return;
    const note = await ask({
      title: "What should it say instead?",
      reason: "Your version",
      ok: "Save",
      tone: "primary",
    });
    if (note === null) return;
    try {
      await giveFeedback(i.id, { version: s.version, verdict, ...(verdict === "edit" ? { edited_text: note } : note ? { note } : {}) });
      toast("Thanks: your answer is kept with this version.", "ok");
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      void feedback.refetch();
    }
  };
  const propose = async () => {
    const reason = await ask({ title: "Propose this plan for approval?", body: "Someone else approves it: you can't decide a plan you asked for.", reason: "Why?", ok: "Propose" });
    if (reason === null) return;
    try {
      await proposePlan(i.id, s.version, reason);
      toast("Proposed. It appears for approval in a moment.", "ok");
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      refresh(i.id);
    }
  };

  return (
    <section className="panel">
      <div className="panel__head">
        {head}
        <Chip tone={tone}>{label}</Chip>
        {s.thin_evidence && <Chip tone="warn">thin evidence</Chip>}
        <span className="panel__meta">
          version {s.version}
          {s.model ? ` · ${s.model}` : ""}
        </span>
        <ConfidenceChip value={s.confidence} />
      </div>
      {s.note && (
        <div className="banner banner--warn">
          <Icon name="alert" size={18} />
          <div className="banner__body">{s.note}</div>
        </div>
      )}
      <div>
        <h3>Cause</h3>
        <p style={{ marginTop: 4 }}>
          {s.cause}{" "}
          <Why>
            <DiagnosisWhy s={s} i={i} />
          </Why>
        </p>
      </div>
      <DiagnosisScope scope={s.scope} timedOut={s.diagnose_timed_out} />
      {s.investigation && (
        <>
          <div className="grid2">
            <div>
              <h3>Likely causes</h3>
              <ol className="ord" style={{ marginTop: 6 }}>
                {s.investigation.likely_causes.map((c) => (
                  <li key={c.cause}>
                    <span>
                      {c.cause} <span className="hint">(lines {c.evidence.join(", ")})</span>
                    </span>
                  </li>
                ))}
              </ol>
            </div>
            <div>
              <h3>What happened</h3>
              <ul className="bul small" style={{ marginTop: 6 }}>
                {s.investigation.timeline.map((t) => (
                  <li key={t}>{t}</li>
                ))}
              </ul>
            </div>
          </div>
          <div className="inset small">
            <b>What the {AGENT_NAMES.diagnose} looked at</b>
            <ul className="bul" style={{ marginTop: 6 }}>
              {s.investigation.tool_calls.map((t, n) => (
                <li key={n}>
                  <span title={t.tool}>{toolLabel(t.tool)}</span>: {t.reason} → {t.found}
                </li>
              ))}
            </ul>
          </div>
        </>
      )}
      <div className="recommendation">
        <h3>Recommendation</h3>
        {/* What to do first, in plain words: no action codes or names. */}
        {s.recommended_plan.length === 1 ? (
          <p className="recommendation__lead">{s.recommended_plan[0]?.preview}</p>
        ) : s.recommended_plan.length ? (
          <ol className="ord recommendation__lead">
            {s.recommended_plan.map((st) => (
              <li key={st.code}>
                <span>{st.preview}</span>
              </li>
            ))}
          </ol>
        ) : (
          <p className="muted recommendation__lead">No action: a person decides what to do.</p>
        )}
        <div className="grid2">
          <div>
            <h4>Steps</h4>
            <ol className="ord" style={{ marginTop: 6 }}>
              {s.steps.map((x) => (
                <li key={x}>
                  <span>{x}</span>
                </li>
              ))}
            </ol>
          </div>
          <div>
            <h4>Risks</h4>
            {s.risks.length ? (
              <ul className="bul" style={{ marginTop: 6 }}>
                {s.risks.map((x) => (
                  <li key={x}>{x}</li>
                ))}
              </ul>
            ) : (
              <p className="muted" style={{ marginTop: 6 }}>
                None named.
              </p>
            )}
          </div>
        </div>
        {open && can.manage && s.recommended_plan.length > 0 && !pending && i.status !== "SUSPECTED" && (
          <button className="btn btn--sm" style={{ marginTop: 8 }} onClick={() => void propose()}>
            Propose this plan for approval
          </button>
        )}
      </div>
      {s.citations.length > 0 && (
        <div>
          <h3>Sources</h3>
          <ul className="bul small" style={{ marginTop: 6 }}>
            {s.citations.map((c) => (
              <li key={c.id}>
                <details>
                  <summary style={{ cursor: "pointer", color: "var(--brand)" }}>
                    [{c.ref}] {c.title}
                  </summary>
                  <p className="inset" style={{ marginTop: 6 }}>
                    {c.content ?? "The passage's text wasn't kept with this version."}
                  </p>
                </details>
              </li>
            ))}
          </ul>
        </div>
      )}
      <div className="sep" />
      <div className="row">
        <Thumbs incidentId={i.id} subject="diagnosis" refId={String(s.version)} hint="Is this right? Your answer improves the next ones." />
        <span className="spacer" />
        <button className="btn btn--sm" onClick={() => void onFeedback("edit")}>
          Edit
        </button>
      </div>
      {!!feedback.data?.length && <FeedbackList items={feedback.data} />}
    </section>
  );
}

/** Who said what about the diagnosis: an edit shows the text they wrote, wrapped, under its line. */
export function FeedbackList({ items }: { items: SolutionFeedback[] }) {
  return (
    <ul className="bul small">
      {items.map((f) => (
        <li key={f.id}>
          <b>{f.given_by}</b>: {f.verdict}
          {f.note ? ` · ${f.note}` : ""}
          {f.edited_text && <blockquote className="quote">{f.edited_text}</blockquote>}
        </li>
      ))}
    </ul>
  );
}

function RejectedPanel({ i, a }: { i: Incident; a: Approval }) {
  const reason = givenReason(a.decision_reason, a.decision_instruction);
  const { can } = useSession();
  const { ask, toast } = useOverlays();
  const refresh = useRefreshIncident();
  const again = async () => {
    const reason = await ask({ title: "Ask for another proposal?", reason: "What changed?", ok: "Ask" });
    if (reason === null) return;
    try {
      await repropose(i.id, reason);
      toast("Asked. A new proposal follows in a moment.", "ok");
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      refresh(i.id);
    }
  };
  return (
    <section className="panel panel--flag-warn">
      <div className="panel__head">
        <h2>The plan was rejected</h2>
      </div>
      <p>
        {a.decided_by}
        {reason ? `: ${reason}` : ""}
      </p>
      {a.decision_instruction && (
        <>
          <span className="hint">Instruction for the Decision agent</span>
          <blockquote className="quote">{a.decision_instruction}</blockquote>
        </>
      )}
      <p className="hint">
        The incident stays open. Ask for another proposal once things have changed, talk it through below, fix it yourself, or
        close it if nothing needs doing.
      </p>
      {can.manage && (
        <div className="row">
          <button className="btn btn--sm" onClick={() => void again()}>
            <Icon name="refresh" /> Ask for another proposal
          </button>
        </div>
      )}
    </section>
  );
}

function ManualPanel({ i, pending, events }: { i: Incident; pending: boolean; events: IncidentEvent[] }) {
  const { ask, toast } = useOverlays();
  const refresh = useRefreshIncident();
  const inHand = i.outcome === "in_hand";
  const taken = [...events].reverse().find((e) => e.type === "MANUAL_TAKEN");
  const act = async () => {
    const note = await ask(
      inHand
        ? { title: "Done by hand?", body: "The incident closes as a manual fix, with your note as its record.", reason: "What did you do?", ok: "Done" }
        : {
            title: "Do it yourself?",
            body: `Aegis won't run its plan.${pending ? " The pending approval is cancelled." : ""}`,
            reason: "What will you do?",
            ok: "Do it myself",
          },
    );
    if (note === null) return;
    try {
      await (inHand ? doneByHand(i.id, note) : doItMyself(i.id, note));
      toast(inHand ? "Closed as a manual fix." : "It's yours. Press Done when it's fixed.", "ok");
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      refresh(i.id);
    }
  };
  return (
    <section className="panel">
      <div className="panel__head">
        <h2>
          <Icon name="wrench" /> {inHand ? "Being done by hand" : "Do it myself"}
        </h2>
      </div>
      <p className="small">
        {inHand
          ? `${String(taken?.data.by ?? taken?.actor ?? "Someone")} took it on: ${String(taken?.data.reason ?? "")}`
          : `Take it on yourself instead of letting Aegis run the plan.${pending ? " The pending approval is cancelled, so nothing runs meanwhile." : ""} Press Done when you've fixed it; the incident closes with your note as its record.`}
      </p>
      <div className="row">
        <button className="btn btn--sm" onClick={() => void act()}>
          <Icon name={inHand ? "check" : "wrench"} /> {inHand ? "Done" : "Do it myself"}
        </button>
      </div>
    </section>
  );
}

const TOOL: Record<string, string> = {
  log_window: "read the log window",
  component_baseline: "checked the component's normal",
  similar_incidents: "looked for similar incidents",
  search_knowledge: "searched the knowledge base",
  recent_incidents: "looked at recent incidents",
  probe_status: "checked the probe results",
  db_activity: "looked at database sessions and slow queries",
};

export function ChatPanel({ i, open }: { i: Incident; open: boolean }) {
  const { toast } = useOverlays();
  const [text, setText] = useState("");
  const [sending, setSending] = useState(false);
  const chat = useQuery({
    queryKey: ["incident", i.id, "chat"],
    queryFn: () => fetchChat(i.id),
    // While the agent is answering, look again every two seconds.
    refetchInterval: (q) => (q.state.data?.at(-1)?.role === "person" ? 2_000 : false),
  });
  const waiting = chat.data?.at(-1)?.role === "person";
  // The agent commits a new solution version when it prepares an updated plan. The Diagnosis card stops looking once
  // it has one, so when the chat reports a version newer than the one it shows, refresh it (and what hangs on it).
  const queries = useQueryClient();
  const refresh = useRefreshIncident();
  const seen = useRef(0);
  const prepared = chat.data?.reduce((n, m) => (m.role === "agent" && m.solution_version ? Math.max(n, m.solution_version) : n), 0) ?? 0;
  useEffect(() => {
    if (prepared <= seen.current) return;
    seen.current = prepared;
    const shown = queries.getQueryData<Solution | null>(["incident", i.id, "solution"])?.version ?? 0;
    if (prepared > shown) refresh(i.id);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [prepared]);
  const send = async () => {
    if (!text.trim()) return;
    setSending(true);
    try {
      await sendChat(i.id, text.trim());
      setText("");
      void chat.refetch();
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      setSending(false);
    }
  };
  return (
    <section className="panel">
      <div className="panel__head">
        <h2>
          <Icon name="chat" /> Talk it through
        </h2>
        <span className="panel__meta">never runs anything</span>
      </div>
      <p className="hint">
        Tell the {AGENT_NAMES.diagnose} what it can't see: how the table is set up, what changed, what you can do today. It may ask back, and
        prepares a new version of the diagnosis when it has enough. Any plan still needs an approval.
      </p>
      <Part q={chat} what="the conversation">
        {(messages) =>
          messages.length ? (
            <div className="chat">
              {messages.map((m) => (
                <div key={m.id} className={`msg msg--${m.role}`}>
                  <span className="who">
                    {m.role === "person" ? m.given_by : AGENT_NAMES.diagnose} · {rel(m.created_at)}
                  </span>
                  {m.text}
                  {m.tool_calls.length > 0 && (
                    <span className="who" style={{ marginTop: 6 }}>
                      First it {m.tool_calls.map((t) => TOOL[t.tool] ?? t.tool).join(", ")}.
                    </span>
                  )}
                  {m.solution_version && (
                    <span className="who" style={{ color: "var(--ok-text)" }}>
                      Prepared diagnosis version {m.solution_version}.
                    </span>
                  )}
                </div>
              ))}
            </div>
          ) : null
        }
      </Part>
      {waiting && (
        <p className="hint">
          <Icon name="sparkles" size={12} /> The {AGENT_NAMES.diagnose} is answering…
        </p>
      )}
      {open ? (
        <div className="row" style={{ alignItems: "flex-end" }}>
          <label className="field" style={{ flex: 1 }}>
            <span className="sr">Your message</span>
            <textarea
              className="ctl"
              rows={2}
              maxLength={2000}
              value={text}
              onChange={(e) => setText(e.target.value)}
              placeholder="e.g. The table was re-created yesterday with a new key column."
            />
          </label>
          <button className="btn btn--primary" onClick={() => void send()} disabled={waiting || sending || !text.trim()}>
            Send
          </button>
        </div>
      ) : (
        <p className="hint">The incident is closed; the conversation is kept as it was.</p>
      )}
    </section>
  );
}

function DecisionsPanel({ i, work, plans }: { i: Incident; work: CodeWork | null; plans: Plan[] }) {
  const name = useActionNames(i.product);
  const decisions = useQuery({ queryKey: ["incident", i.id, "decisions"], queryFn: () => fetchDecisions(i.id), refetchInterval: 15_000 });
  return (
    <section className="panel">
      <div className="panel__head">
        <h2>
          <Icon name="shield" /> Decision: what the gate said
        </h2>
        <span className="panel__meta">decision gate</span>
      </div>
      <Part q={decisions} what="decisions">
        {(list) =>
          list.length ? (
            <ul className="timeline">
              {list.map((d) => {
                const shadow = d.outcome === "SHADOW";
                // A code change was the answer: say so, instead of "investigation only" next to a fix that ran.
                const codeFix = !d.action_code && d.outcome !== "HOLD" ? codeFixDecision(work, plans) : null;
                return (
                  <li key={d.id}>
                    <time>{stamp(d.evaluated_at)}</time>
                    <i style={{ ["--tl" as string]: `var(--${shadow ? "info" : "warn"})` }} />
                    <div>
                      <b>{codeFix ?? (componentDown(i) && !d.action_code && d.outcome !== "HOLD" ? "No automatic action - a person needs to look" : decisionSentence(d, i.tier, d.action_code ? name(d.action_code) : undefined))}</b> {shadow && <Chip>Observe</Chip>}
                      <span className="who">
                        {codeFix ? `The ${AGENT_NAMES.planning} found no runbook action that fits; the code itself needs to change.` : `Check ${d.check_no}: ${decisionWhy(d)}`}{" "}
                        <Why>
                          <DecisionWhy d={d} />
                        </Why>
                      </span>
                    </div>
                  </li>
                );
              })}
            </ul>
          ) : (
            <p className="muted">No decision yet.</p>
          )
        }
      </Part>
      <OversightLine incidentId={i.id} />
    </section>
  );
}

const RUN_TONE: Record<string, Tone> = { succeeded: "ok", running: "info", failed: "bad", refused: "warn", precondition_failed: "warn" };

function RunsPanel({ i, work }: { i: Incident; work: CodeWork | null }) {
  const name = useActionNames(i.product);
  const runs = useQuery({ queryKey: ["incident", i.id, "runs"], queryFn: () => fetchRuns(i.id), refetchInterval: 10_000 });
  const pr = prLink(work);
  return (
    <section className="panel">
      <div className="panel__head">
        <h2>
          <Icon name="play" /> Fix: what ran
        </h2>
        <span className="panel__meta">runbook actions and code fixes</span>
      </div>
      <Part q={runs} what="the runs">
        {(list: ActionRun[]) =>
          list.length || work ? (
            <div className="tbl-wrap">
              <table className="tbl">
                <thead>
                  <tr>
                    <th scope="col">#</th>
                    <th scope="col">Fix</th>
                    <th scope="col">Status</th>
                    <th scope="col">Finished</th>
                  </tr>
                </thead>
                <tbody>
                  {list.map((r) => (
                    <tr key={r.id}>
                      <td className="mono">{r.attempt}</td>
                      <td>
                        <span className="mono">{r.action_code}</span> {name(r.action_code)}
                        {(r.note || r.reason) && <span className="sub">{r.note ?? refusalSentence(r.reason)}</span>}
                      </td>
                      <td>
                        <Chip tone={RUN_TONE[r.status] ?? "neutral"}>{ACTION_STATUS_LABELS[r.status]}</Chip>
                      </td>
                      <td>{r.finished_at ? <Since iso={r.finished_at} /> : "…"}</td>
                    </tr>
                  ))}
                  {work && (
                    <tr>
                      <td className="mono">{list.length + 1}</td>
                      <td>
                        Code fix
                        <span className="sub">
                          Approved by {work.approval.approver}: {codeFixProgress(work)}.{" "}
                          {pr && (
                            <a href={pr.href} target="_blank" rel="noopener noreferrer">
                              {pr.label}
                            </a>
                          )}
                        </span>
                      </td>
                      <td>
                        <Chip tone={CODE_ENDED.includes(work.status) && !["RESOLVED"].includes(work.status) ? "warn" : work.status === "RESOLVED" ? "ok" : "info"}>
                          {CODE_STATUS_LABELS[work.status] ?? work.status}
                        </Chip>
                      </td>
                      <td>{CODE_ENDED.includes(work.status) ? <Since iso={work.updated_at} /> : "…"}</td>
                    </tr>
                  )}
                </tbody>
              </table>
            </div>
          ) : (
            <p className="muted">Nothing has run for this incident.</p>
          )
        }
      </Part>
    </section>
  );
}

function ResolutionPanel({ i }: { i: Incident }) {
  const { can } = useSession();
  const { ask, toast } = useOverlays();
  const resolution = useQuery({ queryKey: ["incident", i.id, "resolution"], queryFn: () => fetchResolution(i.id) });
  // The dialog's choice: read when it closes, so a ref, not state captured when it opened.
  const category = useRef<ResolutionCategory>("false_positive");
  const change = async () => {
    const note = await ask({
      title: "Categorise this incident",
      content: (
        <div className="stack" style={{ gap: 6 }}>
          {CATEGORY_OPTIONS.map((c) => (
            <label key={c.value} className="row" style={{ flexWrap: "nowrap", alignItems: "flex-start" }}>
              <input type="radio" name="cat" defaultChecked={c.value === category.current} onChange={() => (category.current = c.value)} />
              <span>
                <b>{c.label}</b>
                <br />
                <span className="hint">{c.help}</span>
              </span>
            </label>
          ))}
        </div>
      ),
      reason: "Note",
      reasonOptional: true,
      ok: "Save",
    });
    if (note === null) return;
    try {
      await categorise(i.id, { category: category.current, ...(note ? { note } : {}) });
      toast("Categorised.", "ok");
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      void resolution.refetch();
    }
  };
  return (
    <Part q={resolution} what="the resolution record">
      {(r) =>
        r ? (
          <section className={`panel ${r.review_status === "needs_review" ? "panel--flag-warn" : ""}`}>
            <div className="panel__head">
              <h2>
                <Icon name="clip" /> Resolution record
              </h2>
              {r.review_status === "needs_review" && <Chip tone="warn">Needs categorising</Chip>}
            </div>
            <dl className="facts">
              <div>
                <dt>Closed</dt>
                <dd>{stamp(r.closed_at)}</dd>
              </div>
              <div>
                <dt>Time to close</dt>
                <dd>{dur(r.time_to_close_seconds)}</dd>
              </div>
              <div>
                <dt>{r.resolution_type === "action" ? "Action" : "Would-have action"}</dt>
                <dd>
                  {r.action_code ?? "none"}
                  {r.verified ? " · verified" : ""}
                </dd>
              </div>
              <div>
                <dt>Category</dt>
                <dd>{r.category ? CATEGORY_LABELS[r.category] : "Not yet categorised"}</dd>
              </div>
            </dl>
            {r.category_note && (
              <p className="small">
                <span className="muted">Note:</span> {r.category_note}
              </p>
            )}
            {can.manage && r.review_status !== "not_required" && (
              <div className="row">
                <button className="btn btn--sm" onClick={() => void change()}>
                  {r.category ? "Change category" : "Categorise"}
                </button>
              </div>
            )}
          </section>
        ) : null
      }
    </Part>
  );
}


function AuditPanel({ i }: { i: Incident }) {
  const audit = useQuery({ queryKey: ["incident", i.id, "audit"], queryFn: () => fetchIncidentAudit(i.id), refetchInterval: 15_000 });
  return (
    <section className="panel">
      <div className="panel__head">
        <h2>
          <Icon name="lock" /> Audit trail
        </h2>
        <span className="panel__meta">hash-chained</span>
      </div>
      <ChainCheck />
      <Part q={audit} what="the audit trail">
        {(blocks) => <AuditEntries blocks={blocks} />}
      </Part>
    </section>
  );
}
