/* Agents & AI Models (the prototype's agentsPage): Aegis's agents, where the Decision agent is paused, and the AI
   model each agent that calls one uses (story M-05). Models are set up here, open-source servers first; each is
   tested before it is saved. */

import { useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { AGENT, AGENT_KEYS, AGENT_NAMES, codingAgentNames, isSdlcAgent, NEEDS_CODING_MODEL, RETIRED_AGENT_KEYS, SDLC_AGENT_KEYS, type SdlcAgentKey } from "../agents";
import { api, ApiError, post, put } from "../api/client";
import type { Agent, AgentControl, DetectionMode, EnvironmentDetectionMode } from "../api/types";
import { modelRuleMessage } from "../incidents/wording";
import { ModelWarnings } from "../incidents/modelWarnings";
import { MonthlyUsageCard } from "../incidents/usage";
import { useSession } from "../session";
import { Chip, Failed, Icon, Loading, rel, type Tone, EmptyState } from "../ui/kit";
import { useOverlays } from "../ui/overlays";

interface ModelKind {
  label: string;
  family: "open_source" | "hosted";
  url_placeholder: string;
  model_placeholder: string;
  structured_output: Output;
  hint: string;
}
type Output = "json_schema" | "json_object" | "prompt";
interface AIModel {
  id: string;
  name: string;
  kind: string;
  family: ModelKind["family"] | "unknown";
  base_url: string;
  model: string;
  api_key: { set: boolean; hint: string };
  timeout_seconds: number;
  answer_timeout_seconds: number;
  max_input_chars: number;
  outside_network: boolean;
  /** Whether the SDLC Planner, QA and Coder may use it (an Admin marks it). */
  fit_for_coding: boolean;
  structured_output: Output;
  last_test: { ok?: boolean; detail?: string; latency_ms?: number; at?: string };
  used_by: string[];
  warnings?: string[];
  updated_by: string;
  updated_at: string;
}
interface TestResult {
  ok: boolean;
  detail: string;
  latency_ms: number;
}

const OUTPUTS: Record<Output, string> = { json_schema: "JSON schema", json_object: "JSON mode", prompt: "Prompt only" };
const FAMILY: Record<string, [string, Tone]> = {
  open_source: ["Open source · self-hosted", "ok"],
  hosted: ["Hosted", "warn"],
  unknown: ["Unknown kind", "bad"],
};
// The Detect agent's mode in each environment, set by an Admin: whether its verdicts act.
const DETECTION_MODE: Record<DetectionMode, [string, string]> = {
  off: ["Off", "It doesn't run; the fallback decides every candidate."],
  shadow: ["Shadow", "It decides every candidate; its verdict is recorded beside the fallback's, but the fallback's acts."],
  live: ["Live", "Its verdicts open incidents, Suspected incidents and dismissals; the fallback decides when it is paused, slow or unsure."],
};

/** The Detect agent's mode per environment; Admins change it, with a reason. */
function DetectionModes({ modes }: { modes: EnvironmentDetectionMode[] }) {
  const { can, withFreshSignIn } = useSession();
  const { ask, toast } = useOverlays();
  const queries = useQueryClient();
  const change = async (m: EnvironmentDetectionMode, mode: DetectionMode) => {
    const reason = await ask({
      title: `${AGENT_NAMES.detect} in ${m.product} · ${m.environment}: ${DETECTION_MODE[mode][0]}?`,
      body: `${DETECTION_MODE[mode][1]} The next candidate follows it.`,
      reason: "Reason",
      ok: "Change",
    });
    if (reason === null) return;
    try {
      await withFreshSignIn(() => put(`/api/v1/agents/${AGENT.detect}/modes/${m.product}/${m.environment}`, { mode, reason }));
      toast(`${AGENT_NAMES.detect} in ${m.environment} is now ${DETECTION_MODE[mode][0]}.`, "ok");
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      void queries.invalidateQueries({ queryKey: ["agents"] });
    }
  };
  if (!modes.length) return <p className="hint">No environments yet.</p>;
  return (
    <div className="stack" style={{ gap: 6, margin: "8px 0" }}>
      <span className="field__label">Mode in each environment</span>
      {modes.map((m) => (
        <label key={`${m.product}/${m.environment}`} className="row small">
          <span className="mono" style={{ flex: 1 }}>
            {m.product} · {m.environment}
          </span>
          <select
            className="ctl"
            style={{ maxWidth: 130 }}
            value={m.mode}
            disabled={!can.admin}
            title={can.admin ? DETECTION_MODE[m.mode][1] : "Only an Admin changes it"}
            onChange={(e) => void change(m, e.target.value as DetectionMode)}
          >
            {(Object.keys(DETECTION_MODE) as DetectionMode[]).map((k) => (
              <option key={k} value={k}>
                {DETECTION_MODE[k][0]}
              </option>
            ))}
          </select>
        </label>
      ))}
      <span className="hint">
        Shadow: {DETECTION_MODE.shadow[1]} Live: {DETECTION_MODE.live[1]}
      </span>
    </div>
  );
}

const STATUS: Record<string, [string, Tone, string]> = {
  running: ["Running", "ok", "ok"],
  // It calls a model but none is linked: only its fallback decides.
  no_model: ["No AI model", "warn", "warn"],
  degraded: ["Degraded", "warn", "warn"],
  not_deployed: ["Not deployed", "neutral", ""],
  // Registered for a later phase, not built yet.
  planned: ["Planned", "info", ""],
};

const useAgents = (enabled: boolean) => useQuery({ queryKey: ["agents"], queryFn: () => api<Agent[]>("/api/v1/agents"), enabled });
const useModels = (enabled: boolean) => useQuery({ queryKey: ["ai-models"], queryFn: () => api<AIModel[]>("/api/v1/ai-models"), enabled });

export function Agents() {
  const navigate = useNavigate();
  const tab = useParams().tab === "ai-models" ? "ai-models" : "agents";
  return (
    <>
      <div className="page-head">
        <h1>Agents &amp; AI Models</h1>
      </div>
      <p className="lede">Aegis's agents, where each is paused, and the AI model each one that calls a model uses. Models are set up here, open-source servers included.</p>
      <div className="tabs">
        {[
          ["agents", "Agents"],
          ["ai-models", "AI Models"],
        ].map(([id, label]) => (
          <button key={id} className={`tab ${tab === id ? "is-on" : ""}`} onClick={() => navigate(`/agents/${id}`)}>
            {label}
          </button>
        ))}
      </div>
      {tab === "ai-models" ? <ModelsTab /> : <AgentsTab />}
    </>
  );
}

function AgentStatus({ a }: { a: Agent }) {
  const [label, tone, dot] = STATUS[a.status] ?? [a.status, "neutral", ""];
  return (
    <Chip tone={tone}>
      <span className={`dot ${dot ? `dot--${dot}` : ""}`} /> {label}
    </Chip>
  );
}

function AgentsTab() {
  const navigate = useNavigate();
  const { can, withFreshSignIn } = useSession();
  const { ask, toast } = useOverlays();
  const queries = useQueryClient();
  const agents = useAgents(can.stop);
  const models = useModels(can.stop);
  const controls = useQuery({
    queryKey: ["agents", AGENT.planning, "controls"],
    queryFn: () => api<AgentControl[]>(`/api/v1/agents/${AGENT.planning}/controls`),
    enabled: can.stop,
  });
  if (!can.stop)
    return (
      <div className="panel">
        <div className="empty">
          <b>Your role can't see agent controls.</b>Admin, Operator, OnCall and SecOps can.
        </div>
      </div>
    );
  if (agents.isError) return <Failed what="the agents" error={agents.error} />;
  if (!agents.data) return <Loading what="the agents" />;

  const setModel = async (a: Agent, id: string) => {
    const chosen = models.data?.find((m) => m.id === id);
    const reason = await ask({
      title: `${a.name}: ${chosen ? `use ${chosen.name}` : "no model"}?`,
      body: chosen ? "It takes effect within seconds, in every environment." : "Without a model its fallback decides, in every environment.",
      reason: "Reason",
      ok: "Change",
    });
    if (reason === null) return;
    try {
      const saved = await withFreshSignIn(() => post<Agent>(`/api/v1/agents/${a.key}:set-model`, { model_id: id || null, reason }));
      toast(`${a.name} now uses ${chosen?.name ?? "no model"}.`, "ok");
      if (saved?.warnings?.length) toast(saved.warnings.join(" "), "warn");
    } catch (err) {
      // The two rules of the SDLC agents' models are said plainly; any other failure as it came.
      const rule = err instanceof ApiError ? modelRuleMessage(err.code, a.name, chosen?.name ?? "That model") : null;
      toast(rule ?? (err instanceof Error ? err.message : String(err)), "bad");
    } finally {
      void queries.invalidateQueries({ queryKey: ["agents"] });
      void queries.invalidateQueries({ queryKey: ["ai-models"] });
    }
  };

  // "Everywhere" first, then each product and environment it has a control for.
  const rows: AgentControl[] = [
    ...(controls.data?.some((c) => !c.product && !c.environment) ? [] : [{ product: null, environment: null, paused: false } as AgentControl]),
    ...(controls.data ?? []),
  ].sort((x, y) => `${x.product ?? ""}|${x.environment ?? ""}`.localeCompare(`${y.product ?? ""}|${y.environment ?? ""}`));
  const toggle = async (c: AgentControl) => {
    const where = c.product ? `in ${c.product} · ${c.environment ?? "every environment"}` : "everywhere";
    const reason = await ask({
      title: c.paused ? `Resume the ${AGENT_NAMES.planning} ${where}?` : `Pause the ${AGENT_NAMES.planning} ${where}?`,
      body: c.paused ? "Incidents it held are re-evaluated, highest priority first." : "It stops proposing and running actions there; incidents still open and are recorded.",
      reason: "Reason",
      tone: c.paused ? "primary" : "bad",
      ok: c.paused ? "Resume" : "Pause",
    });
    if (reason === null) return;
    const body = { reason, ...(c.product ? { product: c.product } : {}), ...(c.environment ? { environment: c.environment } : {}) };
    try {
      if (c.paused) await withFreshSignIn(() => post(`/api/v1/agents/${AGENT.planning}:resume`, body));
      else await post(`/api/v1/agents/${AGENT.planning}:pause`, body);
      toast(c.paused ? "Resumed." : "Paused.", c.paused ? "ok" : "warn");
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      void queries.invalidateQueries({ queryKey: ["agents", AGENT.planning, "controls"] });
    }
  };

  // The current agents only: the core ones in the backend's order (then any it adds later), the SDLC ones in the order
  // they run. A retired registry row (the planned Coding agent the SDLC agents replaced) is not shown.
  const shown = agents.data.filter((a) => !RETIRED_AGENT_KEYS.includes(a.key));
  const core = [
    ...AGENT_KEYS.map((k) => shown.find((a) => a.key === k)).filter((a): a is Agent => !!a),
    ...shown.filter((a) => !isSdlcAgent(a.key) && !(AGENT_KEYS as readonly string[]).includes(a.key)),
  ];
  const sdlc = SDLC_AGENT_KEYS.map((k) => shown.find((a) => a.key === k)).filter((a): a is Agent => !!a);
  const card = (a: Agent) => {
    // These SDLC agents only take models marked fit for coding. The service enforces it; the list says which are not.
    const codingOnly = NEEDS_CODING_MODEL.includes(a.key as SdlcAgentKey);
    const step = isSdlcAgent(a.key) ? SDLC_AGENT_KEYS.indexOf(a.key) + 1 : 0;
    const more = a.tools.length > 0 || a.guardrails.length > 0 || !!a.triggered_by;
    return (
      <section key={a.key} className="panel agent-card" aria-label={a.name}>
        <div className="agent-card__head">
          <h2>
            <Icon name="bot" /> {a.name}
          </h2>
          <AgentStatus a={a} />
        </div>
        <div className="agent-card__meta">
          {step > 0 && (
            <Chip>
              Step {step} of {SDLC_AGENT_KEYS.length}
            </Chip>
          )}
          <Chip tone="info">Autonomy {a.autonomy_max}</Chip>
          <span className="muted">
            {a.decisions_24h} decisions in 24 h · {a.last_heartbeat_at ? `heartbeat ${rel(a.last_heartbeat_at)}` : "no heartbeat"}
          </span>
        </div>
        <p className="small agent-card__desc" title={a.description}>
          {a.description}
        </p>
        {a.modes && <DetectionModes modes={a.modes} />}
        <ModelWarnings warnings={a.warnings} />
        {more && (
          <details className="agent-card__more">
            <summary>Details</summary>
            {a.triggered_by && (
              <p className="hint">
                <b>Runs when:</b> {a.triggered_by}
              </p>
            )}
            {!!a.tools.length && (
              <p className="hint">
                <b>Tools:</b> <span className="mono">{a.tools.join(", ")}</span>
              </p>
            )}
            {!!a.guardrails.length && (
              <ul className="bul small">
                {a.guardrails.map((g) => (
                  <li key={g}>{g}</li>
                ))}
              </ul>
            )}
          </details>
        )}
        <div className="agent-card__model">
          {a.uses_model ? (
            <label className="field">
              <span className="field__label">AI model</span>
              <select className="ctl" value={a.ai_model_id ?? ""} disabled={!can.admin || !models.data} onChange={(e) => void setModel(a, e.target.value)}>
                <option value="">None (its fallback decides)</option>
                {(models.data ?? []).map((m) => (
                  <option key={m.id} value={m.id}>
                    {m.name} · {m.kind}
                    {codingOnly && !m.fit_for_coding ? " · not fit for coding" : ""}
                  </option>
                ))}
              </select>
              <span className="hint">
                {a.ai_model_id ? "" : "No model: only its fallback decides. "}
                Models are set up under <a onClick={() => navigate("/agents/ai-models")}>AI Models</a>.
              </span>
            </label>
          ) : (
            <span className="hint">Works without an AI model.</span>
          )}
        </div>
      </section>
    );
  };

  return (
    <>
      <div className="page-head">
        <h2>Core agents</h2>
        <span className="panel__meta">{core.length} agents</span>
      </div>
      <div className="agents">{core.map(card)}</div>
      {sdlc.length > 0 && (
        <>
          <div className="page-head" style={{ marginTop: 24 }}>
            <h2>SDLC agents</h2>
            <span className="panel__meta">{sdlc.length} stages</span>
          </div>
          <p className="lede">
            The code-fix service's agents, in the order they run. Once a person approves a code fix they reproduce the fault, plan the change,
            write it, review it and check it in the deployed app. Only models marked fit for coding can be linked to {codingAgentNames()};{" "}
            {AGENT_NAMES.sdlc_reviewer}'s model must differ from {AGENT_NAMES.sdlc_coder}'s.
          </p>
          <div className="agents">{sdlc.map(card)}</div>
        </>
      )}
      <section className="panel" style={{ marginTop: 16 }}>
        <div className="panel__head">
          <h2>
            <Icon name="pause" /> {AGENT_NAMES.planning}: pause and resume
          </h2>
          <span className="panel__meta">pausing: Admin, Operator, OnCall, SecOps · resuming: Admin, recent sign-in</span>
        </div>
        {controls.isError ? (
          <Failed what="where it is paused" error={controls.error} />
        ) : !controls.data ? (
          <Loading what="where it is paused" />
        ) : (
          <div className="tbl-wrap">
            <table className="tbl">
              <thead>
                <tr>
                  <th scope="col">Scope</th>
                  <th scope="col">State</th>
                  <th scope="col" />
                </tr>
              </thead>
              <tbody>
                {rows.map((c) => (
                  <tr key={`${c.product}|${c.environment}`}>
                    <td className="mono">{c.product ? `${c.product} · ${c.environment ?? "every environment"}` : "Everywhere"}</td>
                    <td>{c.paused ? <Chip tone="warn">Paused</Chip> : <Chip tone="ok">Running</Chip>}</td>
                    <td className="num">
                      {c.paused ? (
                        <button className="btn btn--sm" onClick={() => void toggle(c)} disabled={!can.admin} title={can.admin ? undefined : "Only an Admin can resume"}>
                          Resume
                        </button>
                      ) : (
                        <button className="btn btn--sm btn--bad" onClick={() => void toggle(c)}>
                          Pause
                        </button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        <p className="hint" style={{ marginTop: 8 }}>
          Pause it in one environment from that environment's setup under Applications &amp; Environments.
        </p>
      </section>
    </>
  );
}

export function ModelsTab() {
  const { can, withFreshSignIn } = useSession();
  const { ask, toast } = useOverlays();
  const queries = useQueryClient();
  const models = useModels(can.stop);
  const kinds = useQuery({ queryKey: ["ai-models", "kinds"], queryFn: () => api<ModelKind[]>("/api/v1/ai-models/kinds"), enabled: can.stop, staleTime: 600_000 });
  const [testing, setTesting] = useState<string | null>(null);
  // The saved model the form is changing; null: the form adds a new one.
  const [editing, setEditing] = useState<AIModel | null>(null);
  const refresh = () => {
    void queries.invalidateQueries({ queryKey: ["ai-models"] });
    void queries.invalidateQueries({ queryKey: ["agents"] });
  };
  if (!can.stop)
    return (
      <div className="panel">
        <div className="empty">
          <b>Your role can't see the AI models.</b>Admin, Operator, OnCall and SecOps can.
        </div>
      </div>
    );

  const test = async (m: AIModel) => {
    setTesting(m.id);
    try {
      const r = await post<TestResult>(`/api/v1/ai-models/${m.id}:test`);
      toast(r.ok ? `${m.name} answered in ${r.latency_ms} ms.` : `${m.name}: ${r.detail}`, r.ok ? "ok" : "bad");
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      setTesting(null);
    }
  };
  const remove = async (m: AIModel) => {
    const reason = await ask({ title: `Delete ${m.name}?`, body: "No agent uses it. Its settings and key are removed.", reason: "Reason", tone: "bad", ok: "Delete" });
    if (reason === null) return;
    try {
      await withFreshSignIn(() => post<AIModel[]>(`/api/v1/ai-models/${m.id}:delete`, { reason }));
      toast(`${m.name} deleted.`, "ok");
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      refresh();
    }
  };

  return (
    <>
      <ModelWarnings warnings={models.data?.flatMap((m) => m.warnings ?? []).filter((w, n, all) => all.indexOf(w) === n)} />
      <MonthlyUsageCard />
      <div className="grid2">
        <section className="panel">
          <div className="panel__head">
            <h2>
              <Icon name="bot" /> Models
            </h2>
            <span className="panel__meta">Admin only</span>
          </div>
          {models.isError ? (
            <Failed what="the models" error={models.error} />
          ) : !models.data ? (
            <Loading what="the models" />
          ) : !models.data.length ? (
            <EmptyState bare icon="bot" title="No models yet.">
              Add as many as you need on the right, one at a time; then choose one for each agent on the Agents tab. Until an agent has one, its fallback decides.
            </EmptyState>
          ) : (
            models.data.map((m) => {
              const [family, tone] = FAMILY[m.family] ?? FAMILY.unknown!;
              return (
                <div key={m.id} className="inset" style={{ marginBottom: 8 }}>
                  <div className="row">
                    <b style={{ flex: 1 }}>{m.name}</b>
                    <Chip tone={tone}>{family}</Chip>
                    <Chip tone="info">{m.kind}</Chip>
                    <Chip tone={m.fit_for_coding ? "ok" : "neutral"}>{m.fit_for_coding ? "Fit for coding" : "Not fit for coding"}</Chip>
                  </div>
                  <ModelWarnings warnings={m.warnings} />
                  <div className="hint mono">
                    {m.base_url || "built in"} · {m.model} · {OUTPUTS[m.structured_output] ?? m.structured_output}
                    {m.api_key.set ? ` · key …${m.api_key.hint}` : ""}
                  </div>
                  <div className="row small">
                    <span className="muted">Last test: {m.last_test.detail ?? "none"}</span>
                    <span className="spacer" />
                    <span className="muted">{m.used_by.length ? `Used by ${m.used_by.join(", ")}` : "Not used"}</span>
                    <button className="btn btn--sm" onClick={() => void test(m)} disabled={!can.admin || testing === m.id}>
                      {testing === m.id ? "Testing…" : "Test"}
                    </button>
                    <button className="btn btn--sm" onClick={() => setEditing(m)} disabled={!can.admin || editing?.id === m.id} title={can.admin ? undefined : "Admin only"}>
                      {editing?.id === m.id ? "Editing" : "Edit"}
                    </button>
                    <button
                      className="btn btn--sm"
                      onClick={() => void remove(m)}
                      disabled={!can.admin || m.used_by.length > 0}
                      title={m.used_by.length ? "In use: choose another model for its agents first" : can.admin ? undefined : "Admin only"}
                    >
                      Delete
                    </button>
                  </div>
                </div>
              );
            })
          )}
          <p className="hint">
            Open-source models run on Rite's own servers, so data stays inside the network. A server on plain http must be listed in{" "}
            <span className="mono">INTEGRATION_HTTP_ALLOWED_HOSTS</span>. Keys are stored encrypted and never shown again.
          </p>
        </section>
        {kinds.isError ? <Failed what="the kinds of model" error={kinds.error} /> : !kinds.data ? <Loading what="the kinds of model" /> : (
          <ModelForm
            key={editing?.id ?? "new"}
            kinds={kinds.data}
            editing={editing}
            onSaved={() => {
              setEditing(null);
              refresh();
            }}
            onCancel={() => setEditing(null)}
          />
        )}
      </div>
    </>
  );
}

/** Adds a model, or changes the saved one in `editing`: the same form, tested before it saves. */
function ModelForm({ kinds, editing, onSaved, onCancel }: { kinds: ModelKind[]; editing: AIModel | null; onSaved: () => void; onCancel: () => void }) {
  const { can, withFreshSignIn } = useSession();
  const { ask, toast } = useOverlays();
  const first = kinds[0];
  const [f, setF] = useState(() =>
    editing
      ? {
          kind: editing.kind,
          name: editing.name,
          base_url: editing.base_url,
          model: editing.model,
          api_key: "",
          structured_output: editing.structured_output as Output,
          timeout_seconds: String(editing.timeout_seconds),
          answer_timeout_seconds: String(editing.answer_timeout_seconds),
          max_input_chars: String(editing.max_input_chars),
          outside_network: editing.outside_network,
          fit_for_coding: editing.fit_for_coding ?? false,
        }
      : {
          kind: first?.label ?? "",
          name: "",
          base_url: "",
          model: "",
          api_key: "",
          structured_output: (first?.structured_output ?? "json_schema") as Output,
          timeout_seconds: "20",
          answer_timeout_seconds: "40",
          max_input_chars: "24000",
          outside_network: first?.family === "hosted",
          fit_for_coding: false,
        },
  );
  // Changing a model: an empty key box keeps the saved key; this removes it instead.
  const [clearKey, setClearKey] = useState(false);
  const [saving, setSaving] = useState(false);
  const kind = kinds.find((k) => k.label === f.kind) ?? first;
  if (!kind) return null;
  const set = <K extends keyof typeof f>(k: K, v: (typeof f)[K]) => setF((x) => ({ ...x, [k]: v }));

  const save = async () => {
    const body = editing
      ? "Aegis asks it a fixed question with the new settings, and saves them only if it answers. Agents using it switch within seconds."
      : "Aegis asks it a fixed question with no data in it, and saves it only if it answers.";
    const reason = await ask({ title: `Test and save ${f.name || "this model"}?`, body, reason: "Reason", ok: "Test and save" });
    if (reason === null) return;
    setSaving(true);
    try {
      const settings = {
        name: f.name.trim(),
        kind: f.kind,
        base_url: f.base_url.trim(),
        model: f.model.trim(),
        structured_output: f.structured_output,
        timeout_seconds: Number(f.timeout_seconds),
        answer_timeout_seconds: Number(f.answer_timeout_seconds),
        max_input_chars: Number(f.max_input_chars),
        outside_network: f.outside_network,
        fit_for_coding: f.fit_for_coding,
        reason,
        ...(f.api_key ? { api_key: f.api_key } : {}),
      };
      const saved = await withFreshSignIn(() =>
        editing
          ? put<{ model: AIModel; test: TestResult; warnings?: string[] }>(`/api/v1/ai-models/${editing.id}`, { ...settings, clear_api_key: clearKey && !f.api_key })
          : post<{ model: AIModel; test: TestResult; warnings?: string[] }>("/api/v1/ai-models", settings),
      );
      toast(
        editing ? `${saved.model.name} changed: ${saved.test.detail}.` : `${saved.model.name} saved: ${saved.test.detail}. Choose it for an agent on the Agents tab.`,
        "ok",
      );
      if (saved.warnings?.length) toast(saved.warnings.join(" "), "warn");
      setF((x) => ({ ...x, name: "", base_url: "", model: "", api_key: "" }));
      onSaved();
    } catch (err) {
      // Taking the mark off a model the SDLC Planner, QA or Coder uses is refused by the same rule.
      const rule = err instanceof ApiError ? modelRuleMessage(err.code, "an SDLC agent", f.name.trim() || "This model") : null;
      toast(rule ?? (err instanceof Error ? err.message : String(err)), "bad");
    } finally {
      setSaving(false);
    }
  };

  return (
    <section className="panel">
      <div className="panel__head">
        <h2>
          <Icon name="bot" /> {editing ? `Change ${editing.name}` : "Add a model"}
        </h2>
      </div>
      <div className="form">
        <label className="field">
          <span className="field__label">Kind</span>
          <select
            className="ctl"
            value={f.kind}
            onChange={(e) => {
              const k = kinds.find((x) => x.label === e.target.value);
              setF((x) => ({ ...x, kind: e.target.value, structured_output: k?.structured_output ?? x.structured_output, outside_network: k?.family === "hosted" }));
            }}
          >
            {kinds.map((k) => (
              <option key={k.label}>{k.label}</option>
            ))}
          </select>
          <span className="hint">{kind.hint}</span>
        </label>
        <label className="field">
          <span className="field__label">Name</span>
          <input className="ctl" autoComplete="off" placeholder="e.g. Local Qwen" value={f.name} maxLength={80} onChange={(e) => set("name", e.target.value)} />
        </label>
        <label className="field">
          <span className="field__label">Base URL</span>
          <input className="ctl mono" autoComplete="off" placeholder={kind.url_placeholder} value={f.base_url} maxLength={500} onChange={(e) => set("base_url", e.target.value)} />
        </label>
        <label className="field">
          <span className="field__label">Model</span>
          <input className="ctl mono" name="model-name" autoComplete="off" data-1p-ignore data-lpignore="true" placeholder={kind.model_placeholder} value={f.model} maxLength={120} onChange={(e) => set("model", e.target.value)} />
        </label>
        <label className="field">
          <span className="field__label">API key {kind.family === "open_source" ? "(usually none)" : ""}</span>
          <input
            className="ctl"
            type="password"
            name="model-api-key"
            autoComplete="new-password"
            data-1p-ignore
            data-lpignore="true"
            placeholder={editing?.api_key.set ? `Saved key …${editing.api_key.hint}; leave empty to keep it` : undefined}
            value={f.api_key}
            onChange={(e) => set("api_key", e.target.value)}
          />
        </label>
        {editing?.api_key.set && !f.api_key && (
          <label className="row small" style={{ cursor: "pointer" }}>
            <input type="checkbox" checked={clearKey} onChange={(e) => setClearKey(e.target.checked)} /> Remove the saved key
          </label>
        )}
        <label className="field">
          <span className="field__label">Structured output</span>
          <select className="ctl" value={f.structured_output} onChange={(e) => set("structured_output", e.target.value as Output)}>
            {Object.entries(OUTPUTS).map(([v, l]) => (
              <option key={v} value={v}>
                {l}
              </option>
            ))}
          </select>
          <span className="hint">How the server is asked for JSON. Aegis checks every answer either way.</span>
        </label>
        <div className="form__group">
          <label className="row small" style={{ cursor: "pointer" }}>
            <input type="checkbox" checked={f.outside_network} onChange={(e) => set("outside_network", e.target.checked)} /> Data sent to it leaves Rite's network
          </label>
          <label className="row small" style={{ cursor: "pointer" }}>
            <input type="checkbox" checked={f.fit_for_coding} onChange={(e) => set("fit_for_coding", e.target.checked)} /> Fit for coding
          </label>
          <span className="hint">
            Only a model marked fit for coding can be the model of {codingAgentNames("or")}.
          </span>
        </div>
        <div className="row">
          <label className="field" style={{ flex: 1 }}>
            <span className="field__label">Timeout (s)</span>
            <input className="ctl" type="number" min={1} max={600} value={f.timeout_seconds} onChange={(e) => set("timeout_seconds", e.target.value)} />
          </label>
          <label className="field" style={{ flex: 1 }}>
            <span className="field__label">Whole answers (s)</span>
            <input className="ctl" type="number" min={1} max={600} value={f.answer_timeout_seconds} onChange={(e) => set("answer_timeout_seconds", e.target.value)} />
          </label>
        </div>
        <div className="row">
          <button className="btn btn--primary" onClick={() => void save()} disabled={!can.admin || saving || !f.name.trim()}>
            <Icon name="check" /> {saving ? "Testing…" : "Test and save"}
          </button>
          {editing && (
            <button className="btn" onClick={onCancel} disabled={saving}>
              Cancel
            </button>
          )}
        </div>
        <p className="hint">Aegis asks the model a fixed question with no data in it, and saves it only if it answers.</p>
      </div>
    </section>
  );
}
