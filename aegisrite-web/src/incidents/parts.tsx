/* Panels shared by Incidents & Approvals and the incident page: the approval card and the suspected panel (the
   prototype's approvalCard and suspectedPanel), on the real approval and incident. */

import { ConfidenceChip } from "./confidence";
import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { ApiError } from "../api/client";
import { confirmIncident, decide, dismissIncident, fetchActions, muteIncidentErrors } from "../api/incidents";
import { AGENT_NAMES } from "../agents";
import type { Approval, Incident, PlanFit } from "../api/types";
import { useSession } from "../session";
import { givenReason, INSTRUCTION_MAX, INSTRUCTION_MIN } from "./wording";
import { Chip, Icon, Prio, rel, stamp, type Tone } from "../ui/kit";
import { faultLabel, incidentTitle, ruleAndEntity } from "./wording";
import { useOverlays } from "../ui/overlays";

export const CHECKS: Record<number, string> = {
  1: "The kill switch overrides everything",
  4: "Nothing executes in Shadow",
  7: "Supervised mode: Auto-tier actions need approval",
  8: "Approve tier: a person must approve",
  9: "Human and Investigate tiers take no automatic action",
  10: "All checks passed",
};

/** The pack's action names, for "A01 Re-queue table". */
export function useActionNames(product: string): (code: string) => string {
  const actions = useQuery({ queryKey: ["actions", product], queryFn: () => fetchActions(product), staleTime: 300_000 });
  return (code) => actions.data?.find((a) => a.code === code)?.name ?? code;
}

/** Refresh everything an incident's page and lists show, after a change. */
export function useRefreshIncident() {
  const queries = useQueryClient();
  return (id?: string) => {
    void queries.invalidateQueries({ queryKey: ["incidents"] });
    void queries.invalidateQueries({ queryKey: ["approvals"] });
    if (id) void queries.invalidateQueries({ queryKey: ["incident", id] });
  };
}

const STATE_LABEL: Record<string, [string, Tone]> = {
  pending: ["Awaiting a decision", "warn"],
  approved: ["Approved", "ok"],
  rejected: ["Rejected", "bad"],
  expired: ["Expired", "neutral"],
  cancelled: ["Cancelled", "neutral"],
};

/** How often, and for how long, a decision that was accepted but not yet recorded is looked for. */
const RECORDING_EVERY_MS = 1_500;
const RECORDING_FOR_MS = 30_000;

export function ApprovalCard({ a, incident, showIncident }: { a: Approval; incident?: Incident; showIncident: boolean }) {
  const { user, can, withFreshSignIn } = useSession();
  const { askDetailed, toast } = useOverlays();
  const refresh = useRefreshIncident();
  const name = useActionNames(a.product);
  const pending = a.state === "pending";
  const barred = !!user && [a.requested_by, a.raised_by].includes(user.email);
  const rejectedReason = givenReason(a.decision_reason, a.decision_instruction);
  const pv = a.preview ?? {};
  const steps = a.plan?.length ? a.plan : null;
  const boxes = steps ? [...new Set(steps.flatMap((s) => s.boxes ?? []))] : pv.boxes ?? [];
  const entity = (a.parameters?.table as string | undefined) ?? incident?.entity ?? a.entity;
  const [label, tone] = STATE_LABEL[a.state] ?? [a.state, "neutral"];
  // The decision was accepted but the worker hasn't recorded it yet: keep the buttons off and look again.
  const [recording, setRecording] = useState(false);
  const waiting = recording && pending;

  useEffect(() => {
    if (!recording) return;
    if (!pending) {
      setRecording(false);
      return;
    }
    const poll = window.setInterval(() => refresh(a.incident_id), RECORDING_EVERY_MS);
    const stop = window.setTimeout(() => setRecording(false), RECORDING_FOR_MS);
    return () => {
      window.clearInterval(poll);
      window.clearTimeout(stop);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [recording, pending, a.incident_id]);

  const onDecide = async (approve: boolean) => {
    const answer = await askDetailed({
      title: approve ? `Approve ${a.action_code} ${name(a.action_code)}?` : `Reject ${a.action_code}?`,
      body: approve
        ? "Aegis checks the precondition again, then calls the product with a single-use signed token."
        : "Nothing runs. The incident stays open. If you give an instruction, the Decision agent makes a new plan that goes through approval again.",
      reason: "Reason",
      reasonOrExtra: !approve,
      extra: approve
        ? undefined
        : {
            label: "Instruction for the Decision agent",
            hint: `Optional, ${INSTRUCTION_MIN} to ${INSTRUCTION_MAX} characters. The Decision agent will make a new plan that follows this. Give this, a reason, or both.`,
            min: INSTRUCTION_MIN,
            max: INSTRUCTION_MAX,
          },
      ok: approve ? "Approve" : "Reject",
      tone: approve ? "primary" : "bad",
    });
    if (answer === null) return;
    try {
      const decided = await withFreshSignIn(() => decide(a.id, approve, answer.reason, answer.extra));
      toast(
        decided.settled ? (approve ? `Approved: ${a.action_code} runs next.` : "Rejected: nothing runs.") : "Decision accepted; it's being recorded.",
        approve ? "ok" : "info",
      );
      if (!decided.settled) setRecording(true);
    } catch (err) {
      if (err instanceof ApiError && err.code === "ALREADY_DECIDED") {
        const by = err.details?.decided_by;
        toast(`It was already decided${typeof by === "string" && by ? `: ${by}` : ""}.`, "info");
      } else toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      refresh(a.incident_id);
    }
  };

  return (
    <section className={`panel ${pending ? "panel--flag-warn" : ""}`}>
      <div className="panel__head">
        <h2>
          <Icon name="gavel" /> {pending ? "Proposed action" : "The plan"}: {name(a.action_code)} on {entity}
        </h2>
        <Chip tone={tone}>{label}</Chip>
        {pending && <span className="panel__meta">waiting {rel(a.requested_at).replace(" ago", "")}</span>}
      </div>
      {showIncident && (
        <>
          <div className="row small">
            <Link className="id" to={`/incident/${a.incident_id}`}>
              {a.incident_key ?? "incident"}
            </Link>
            {a.priority && <Prio p={a.priority} />}
            <span>{a.incident_title}</span>
            <span className="mono muted">
              {a.environment} · {faultLabel({ rule_id: a.rule_id })}
            </span>
          </div>
          {a.solution_summary && (
            <p className="small">
              <span className="muted">{a.solution_source === "agent" ? "Diagnosis" : "Catalog workaround"}:</span> {a.solution_summary}
            </p>
          )}
        </>
      )}
      <p className="hint">{CHECKS[a.gate_check] ?? "A person must approve"}.</p>
      {a.fit && <FitNote fit={a.fit} />}
      <div className="grid2">
        <div>
          <span className="k">{steps && steps.length > 1 ? `The ${steps.length} calls that run if approved` : "The call that runs if approved"}</span>
          <pre className="code" style={{ marginTop: 4 }}>
            {steps
              ? steps.map((s) => `${s.step + 1}. ${s.call.method} ${s.call.url}\n   parameters ${JSON.stringify(s.parameters)}`).join("\n")
              : `${pv.method ?? "POST"} ${pv.url ?? ""}\nparameters ${JSON.stringify(a.parameters)}${pv.idempotency_key ? `\nIdempotency-Key ${pv.idempotency_key}` : ""}`}
          </pre>
        </div>
        <table className="kv">
          <tbody>
            <tr>
              <th scope="row">Precondition</th>
              <td>
                {steps?.[0]?.precondition && (
                  <>
                    {steps[0].precondition}
                    <br />
                  </>
                )}
                {a.precondition_ok === false ? (
                  <Chip tone="bad">Doesn't hold</Chip>
                ) : a.precondition_ok ? (
                  <Chip tone="ok">Holds</Chip>
                ) : (
                  <Chip>Not checked</Chip>
                )}{" "}
                <span className="hint">{a.precondition_reason ?? "Checked again just before the call."}</span>
              </td>
            </tr>
            <tr>
              <th scope="row">On the map</th>
              <td>
                {boxes.length ? (
                  boxes.map((b) => (
                    <Chip key={b} tone="info">
                      {b}
                    </Chip>
                  ))
                ) : (
                  <span className="hint">No box of the kind it changes is on {a.environment}'s map</span>
                )}
              </td>
            </tr>
            <tr>
              <th scope="row">If it goes wrong</th>
              <td>{pv.rollback ?? steps?.[0]?.rollback ?? "No rollback described"}</td>
            </tr>
            <tr>
              <th scope="row">Requested</th>
              <td>
                {stamp(a.requested_at)} by {a.requested_by}
              </td>
            </tr>
            <tr>
              <th scope="row">{pending ? "Escalates · expires" : "Decided"}</th>
              <td>
                {pending
                  ? `${stamp(a.escalate_at)} · ${stamp(a.expires_at)}`
                  : `${stamp(a.decided_at)}${a.decided_by ? ` by ${a.decided_by}` : ""}${rejectedReason ? `: ${rejectedReason}` : ""}`}
              </td>
            </tr>
            {!pending && a.decision_instruction && (
              <tr>
                <th scope="row">Instruction for the Decision agent</th>
                <td>
                  <blockquote className="quote">{a.decision_instruction}</blockquote>
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
      {pending &&
        (barred ? (
          <div className="banner banner--warn">
            <Icon name="alert" size={18} />
            <div className="banner__body">You asked for this plan or raised the incident, so someone else must decide it.</div>
          </div>
        ) : can.approve ? (
          <div className="row">
            {waiting && <span className="hint">Recording your decision…</span>}
            <span className="spacer" />
            <button className="btn btn--bad" onClick={() => void onDecide(false)} disabled={waiting}>
              <Icon name="x" /> Reject
            </button>
            <button className="btn btn--primary" onClick={() => void onDecide(true)} disabled={waiting}>
              <Icon name="check" /> Approve
            </button>
          </div>
        ) : (
          <p className="hint">Your role doesn't approve plans.</p>
        ))}
    </section>
  );
}

export function SuspectedPanel({ i, showIncident }: { i: Incident; showIncident: boolean }) {
  const { can } = useSession();
  const { ask, toast } = useOverlays();
  const refresh = useRefreshIncident();
  const act = async (confirm: boolean) => {
    const reason = await ask({
      title: confirm ? "Confirm it's a real fault?" : "Dismiss as a false positive?",
      body: confirm ? "It becomes an open incident and gets a proposal." : "It closes, and the reason is kept as feedback for detection.",
      reason: "Reason",
      reasonOptional: confirm,
      ok: confirm ? "Confirm" : "Dismiss",
      tone: confirm ? "primary" : "bad",
    });
    if (reason === null) return;
    try {
      await (confirm ? confirmIncident(i.id, reason) : dismissIncident(i.id, reason));
      toast(confirm ? "Confirmed: a proposal follows." : "Dismissed as a false positive.", "ok");
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      refresh(i.id);
    }
  };
  // Raised by an error pattern no rule knows (U01, or a storm of them): it can be muted as noise.
  const mutable = i.rule_id === "U01" || i.rule_id === "U02";
  const mute = async () => {
    const reason = await ask({
      title: "Mute this error and dismiss?",
      body: "Its error pattern stays counted in Log Patterns but never opens an incident again until someone unmutes it there. This incident closes as a false positive.",
      reason: "Reason",
      ok: "Mute and dismiss",
      tone: "bad",
    });
    if (reason === null) return;
    try {
      const done = await muteIncidentErrors(i.id, reason);
      const n = done.patterns.length;
      toast(`Muted ${n} error pattern${n === 1 ? "" : "s"}${done.dismissed ? " and dismissed" : ""}.`, "ok");
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      refresh(i.id);
    }
  };
  return (
    <section className="panel panel--flag-warn">
      <div className="panel__head">
        <h2>
          <Icon name="alert" /> Suspected: is this a real fault?
        </h2>
        <ConfidenceChip value={i.confidence} />
      </div>
      {showIncident && (
        <div className="row small">
          <Link className="id" to={`/incident/${i.id}`}>
            {i.incident_key}
          </Link>
          <span>{incidentTitle(i)}</span>
          <span className="mono muted">
            {i.environment} · {ruleAndEntity(i)}
          </span>
        </div>
      )}
      <p className="small">
        It was opened with low confidence, so nothing will be proposed until someone confirms it. Dismissing it closes it as a
        false positive, and the reason is kept as feedback.
        {mutable && " If its error is normal for this application, mute it so it never opens an incident again."}
      </p>
      {can.manage ? (
        <div className="row">
          <span className="spacer" />
          {mutable && (
            <button className="btn" onClick={() => void mute()} title="It is noise: dismiss it and never open an incident for this error again">
              <Icon name="x" /> Mute this error
            </button>
          )}
          <button className="btn" onClick={() => void act(false)}>
            <Icon name="x" /> Dismiss
          </button>
          <button className="btn btn--primary" onClick={() => void act(true)}>
            <Icon name="check" /> Confirm
          </button>
        </div>
      ) : (
        <p className="hint">Admins and Operators confirm or dismiss.</p>
      )}
    </section>
  );
}

const SKIPPED: Record<string, string> = {
  no_model: `no AI model is linked to the ${AGENT_NAMES.planning}`,
  model_down: "its AI model is down",
  timeout: "its AI model took too long",
  invalid: "its AI model's answer couldn't be used",
};

/** How sure the Planning agent's model is that the plan fits this incident, and why (story R-01). */
export function FitNote({ fit }: { fit: PlanFit }) {
  if (!fit.checked)
    return (
      <p className="hint">
        <Icon name="info" size={12} /> Not checked against the incident: {SKIPPED[fit.skipped ?? ""] ?? fit.skipped ?? "no reason given"}. The plan is the
        fault's own, from the Catalog.
      </p>
    );
  const doubtful = fit.verdict === "doubtful";
  return (
    <div className={`banner ${doubtful ? "banner--warn" : ""}`} style={{ margin: "8px 0" }}>
      <Icon name={doubtful ? "alert" : "check"} size={18} />
      <div className="banner__body">
        <b>{doubtful ? `${AGENT_NAMES.planning} doubts this plan fits the incident` : `${AGENT_NAMES.planning} expects the plan to fit the incident`}.</b>{" "}
        {fit.confidence != null && (
          <ConfidenceChip value={fit.confidence} />
        )}{" "}
        {fit.reasoning}
        {!!fit.concerns?.length && (
          <ul className="bul small" style={{ marginTop: 4 }}>
            {fit.concerns.map((c) => (
              <li key={c}>{c}</li>
            ))}
          </ul>
        )}
        {fit.model && <span className="hint"> · {fit.model}</span>}
      </div>
    </div>
  );
}
