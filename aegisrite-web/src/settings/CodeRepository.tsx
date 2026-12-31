/* The "Code repository" section of an environment's setup: where this application's code fixes go (GitHub, GitLab,
   Bitbucket Cloud or Azure DevOps), shared by the application's environments, and what this environment does with it
   (on or off, its base branch, where the deployed app and its version answer, whether QA may write). Saving registers
   the environment with the SDLC service; if the service can't be reached the setting is kept and can be registered again.
   Everyone reads it; an Admin changes it. */

import { useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  fetchRepository,
  registerRepositoryEnvironment,
  removeRepository,
  repositoryKey,
  saveRepository,
  saveRepositoryEnvironment,
  testRepository,
  type CodeHost,
  type CodeRepositoryInfo,
  type StepCheck,
} from "../api/settings";
import type { Environment, Product } from "../api/types";
import { useSession } from "../session";
import { Chip, Failed, Loading } from "../ui/kit";
import { useOverlays } from "../ui/overlays";

export const HOSTS: Record<CodeHost, { label: string; owner: string; ownerHint: string; example: string; help: string }> = {
  github: {
    label: "GitHub",
    owner: "Account or organization",
    ownerHint: "rite-digital",
    example: "ritesync",
    help: "The owner is the account or organization in the address: github.com/rite-digital/ritesync. The Aegis GitHub App must be installed on that repository.",
  },
  gitlab: {
    label: "GitLab",
    owner: "Group (with subgroups)",
    ownerHint: "rite/platform",
    example: "ritesync",
    help: "The owner is the group path before the project, subgroups separated by a slash: gitlab.com/rite/platform/ritesync. Add the address below only for a self-managed GitLab.",
  },
  bitbucket: {
    label: "Bitbucket Cloud",
    owner: "Workspace",
    ownerHint: "rite-workspace",
    example: "ritesync",
    help: "The owner is the workspace in the address: bitbucket.org/rite-workspace/ritesync. Only Bitbucket Cloud is supported.",
  },
  azure: {
    label: "Azure DevOps",
    owner: "Organization/project",
    ownerHint: "rite-org/Platform",
    example: "ritesync",
    help: "The owner is the organization and the project joined by a slash: dev.azure.com/rite-org/Platform/_git/ritesync.",
  },
};

const DEFAULT_BRANCH: Record<string, string> = { dev: "develop", develop: "develop", prod: "main", production: "main" };
const branchFor = (env: string) => DEFAULT_BRANCH[env.toLowerCase()] ?? "main";

/** Where an incident's code-fix 409 "no repository" sends people. */
export const codeRepositoryPath = (product: string, env: string) => `/apps/${product}/${env}#code-repository`;

interface Form {
  provider: CodeHost;
  owner: string;
  name: string;
  host_url: string;
  enabled: boolean;
  base_branch: string;
  app_url: string;
  version_url: string;
  allow_writes: boolean;
}

function formOf(data: CodeRepositoryInfo | undefined, envKey: string): Form {
  const env = data?.environments.find((x) => x.environment === envKey);
  return {
    provider: data?.provider ?? "github",
    owner: data?.owner ?? "",
    name: data?.name ?? "",
    host_url: data?.host_url ?? "",
    enabled: env?.configured ? env.enabled : true,
    base_branch: env?.base_branch ?? branchFor(envKey),
    app_url: env?.app_url ?? "",
    version_url: env?.version_url ?? "",
    allow_writes: env?.allow_writes ?? false,
  };
}

const orNull = (s: string) => (s.trim() === "" ? null : s.trim());

export function CodeRepositorySection({ p, e }: { p: Product; e: Environment }) {
  const { can, withFreshSignIn } = useSession();
  const { ask, toast } = useOverlays();
  const queries = useQueryClient();
  const q = useQuery({ queryKey: repositoryKey(p.key), queryFn: () => fetchRepository(p.key) });
  const [form, setForm] = useState<Form>(() => formOf(undefined, e.key));
  const [checks, setChecks] = useState<StepCheck[] | null>(null);
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    if (q.data) setForm(formOf(q.data, e.key));
  }, [q.data, e.key]);

  const set = <K extends keyof Form>(k: K, v: Form[K]) => setForm((f) => ({ ...f, [k]: v }));
  const host = HOSTS[form.provider];
  const env = q.data?.environments.find((x) => x.environment === e.key);
  const fields = () => ({ provider: form.provider, owner: form.owner.trim(), name: form.name.trim(), host_url: form.provider === "gitlab" ? orNull(form.host_url) : null });
  const complete = form.owner.trim() !== "" && form.name.trim() !== "" && form.base_branch.trim() !== "";
  const where = `${p.name} ${e.key}`;

  const guard = async (work: () => Promise<void>) => {
    setBusy(true);
    try {
      await work();
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      setBusy(false);
    }
  };
  const keep = (data: CodeRepositoryInfo) => queries.setQueryData(repositoryKey(p.key), data);
  const outcome = (data: CodeRepositoryInfo) => {
    const now = data.environments.find((x) => x.environment === e.key);
    if (now && !now.registered && now.configured) toast("Saved, not yet registered with the SDLC service. Use Retry when it is reachable.", "warn");
    else toast(now?.enabled === false ? "Saved: code fixes are off for this environment." : "Saved and registered with the SDLC service.", "ok");
  };

  const save = () =>
    guard(async () => {
      const reason = await ask({
        title: `Save the code repository for ${where}?`,
        body: `Code fixes for ${where} go to ${host.label} ${form.owner.trim()}/${form.name.trim()}, branch ${form.base_branch.trim()}. Aegis registers it with the SDLC service. The owner and name are shared by every environment of ${p.name}.`,
        reason: "Reason",
        ok: "Save",
      });
      if (reason === null) return;
      const sameRepo =
        q.data?.source === "app" &&
        q.data.provider === form.provider &&
        q.data.owner === form.owner.trim() &&
        q.data.name === form.name.trim() &&
        (q.data.host_url ?? "") === (fields().host_url ?? "");
      await withFreshSignIn(async () => {
        if (!sameRepo) keep(await saveRepository(p.key, fields(), reason));
        keep(
          await saveRepositoryEnvironment(
            p.key,
            e.key,
            { enabled: form.enabled, base_branch: form.base_branch.trim(), app_url: orNull(form.app_url), version_url: orNull(form.version_url), allow_writes: form.allow_writes },
            reason,
          ),
        );
      });
      outcome(queries.getQueryData<CodeRepositoryInfo>(repositoryKey(p.key))!);
    });

  const retry = () =>
    guard(async () => {
      const data = await withFreshSignIn(() => registerRepositoryEnvironment(p.key, e.key));
      keep(data);
      outcome(data);
    });

  const remove = () =>
    guard(async () => {
      const reason = await ask({
        title: `Remove the code repository of ${p.name}?`,
        body: `Code fixes for every environment of ${p.name} are refused until one is set again, and the SDLC service is told to forget it. If the server has a SDLC_REPOSITORIES entry, that applies again.`,
        reason: "Reason",
        ok: "Remove",
        tone: "bad",
      });
      if (reason === null) return;
      keep(await withFreshSignIn(() => removeRepository(p.key, reason)));
      setChecks(null);
      toast(`Code repository of ${p.name} removed.`, "ok");
    });

  const test = () =>
    guard(async () => {
      setChecks(await testRepository(p.key, fields(), form.base_branch.trim()));
    });

  return (
    <section className="panel" id="code-repository" style={{ marginTop: 16 }}>
      <div className="panel__head">
        <h2>Code repository</h2>
        {q.data?.configured && env?.configured && env.enabled && (
          <Chip tone={env.registered ? "ok" : "warn"}>{env.registered ? "Registered with SDLC" : "Saved, not yet registered with SDLC"}</Chip>
        )}
        <span className="panel__meta">where code fixes for {where} go</span>
      </div>
      {q.isError ? (
        <Failed what="the code repository" error={q.error} />
      ) : !q.data ? (
        <Loading what="the code repository" />
      ) : !can.admin ? (
        <ReadOnly data={q.data} envKey={e.key} />
      ) : (
        <div className="stack" style={{ gap: 12 }}>
          {q.data.source === "env" && (
            <p className="hint">
              Using the server's setting ({q.data.owner}/{q.data.name} on GitHub, one branch for every environment). Saving here replaces it for {p.name}.
            </p>
          )}
          <div className="stack" style={{ gap: 8 }}>
            <b>Repository (every environment of {p.name})</b>
            <label className="row small">
              <span style={{ minWidth: 150 }}>Code host</span>
              <select className="ctl" aria-label="Code host" value={form.provider} onChange={(x) => set("provider", x.target.value as CodeHost)}>
                {(Object.keys(HOSTS) as CodeHost[]).map((h) => (
                  <option key={h} value={h}>
                    {HOSTS[h].label}
                  </option>
                ))}
              </select>
            </label>
            <p className="hint">{host.help}</p>
            <label className="row small">
              <span style={{ minWidth: 150 }}>{host.owner}</span>
              <input className="ctl mono" aria-label="Owner" placeholder={host.ownerHint} value={form.owner} maxLength={200} onChange={(x) => set("owner", x.target.value)} />
            </label>
            <label className="row small">
              <span style={{ minWidth: 150 }}>Repository name</span>
              <input className="ctl mono" aria-label="Repository name" placeholder={host.example} value={form.name} maxLength={100} onChange={(x) => set("name", x.target.value)} />
            </label>
            {form.provider === "gitlab" && (
              <label className="row small">
                <span style={{ minWidth: 150 }}>GitLab address</span>
                <input
                  className="ctl mono"
                  aria-label="GitLab address"
                  placeholder="https://gitlab.example.com (leave empty for gitlab.com)"
                  value={form.host_url}
                  onChange={(x) => set("host_url", x.target.value)}
                />
              </label>
            )}
          </div>
          <div className="stack" style={{ gap: 8 }}>
            <b>{e.key} environment</b>
            <label className="row small">
              <input type="checkbox" aria-label="Code fixes on for this environment" checked={form.enabled} onChange={(x) => set("enabled", x.target.checked)} />
              <span>Send code fixes for {e.key} to this repository</span>
            </label>
            <label className="row small">
              <span style={{ minWidth: 150 }}>Base branch</span>
              <input className="ctl mono" aria-label="Base branch" value={form.base_branch} maxLength={255} onChange={(x) => set("base_branch", x.target.value)} />
            </label>
            <p className="hint">The branch a fix is made from and its pull request goes to, such as develop for a test environment and main for production.</p>
            <label className="row small">
              <span style={{ minWidth: 150 }}>App address</span>
              <input className="ctl mono" aria-label="App address" placeholder="https://dev.example.com" value={form.app_url} onChange={(x) => set("app_url", x.target.value)} />
            </label>
            <label className="row small">
              <span style={{ minWidth: 150 }}>Version address</span>
              <input className="ctl mono" aria-label="Version address" placeholder="https://dev.example.com/version" value={form.version_url} onChange={(x) => set("version_url", x.target.value)} />
            </label>
            <p className="hint">The SDLC service tests a change against the app address, and reads the version address to see that a deploy has landed.</p>
            <label className="row small">
              <input type="checkbox" aria-label="Allow the tests to write" checked={form.allow_writes} onChange={(x) => set("allow_writes", x.target.checked)} />
              <span>Let the tests change data in this app (leave off for production)</span>
            </label>
          </div>
          {env?.configured && !env.registered && env.sdlc_message && <p className="small">Not registered yet: {env.sdlc_message}</p>}
          <div className="row">
            <button className="btn btn--primary" disabled={busy || !complete} onClick={() => void save()}>
              Save
            </button>
            <button className="btn" disabled={busy || !complete} onClick={() => void test()}>
              Test
            </button>
            {env?.configured && !env.registered && (
              <button className="btn" disabled={busy} onClick={() => void retry()}>
                Retry
              </button>
            )}
            <button className="btn btn--bad" disabled={busy || q.data.source !== "app"} onClick={() => void remove()}>
              Remove
            </button>
          </div>
          {checks && (
            <ul className="small" style={{ margin: 0, paddingLeft: 18 }}>
              {checks.map((c) => (
                <li key={c.name}>
                  <Chip tone={c.ok ? "ok" : "bad"}>{c.ok ? "Passed" : "Failed"}</Chip> {c.name}: {c.detail}
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
    </section>
  );
}

function ReadOnly({ data, envKey }: { data: CodeRepositoryInfo; envKey: string }) {
  const env = data.environments.find((x) => x.environment === envKey);
  if (!data.configured) return <p className="muted">No code repository is set, so code fixes are refused here. An Admin sets it.</p>;
  return (
    <>
      <dl className="kv">
        <dt>Code host</dt>
        <dd>{data.provider ? HOSTS[data.provider].label : ""}</dd>
        <dt>Repository</dt>
        <dd className="mono">
          {data.owner}/{data.name}
        </dd>
        {data.host_url && (
          <>
            <dt>GitLab address</dt>
            <dd className="mono">{data.host_url}</dd>
          </>
        )}
        <dt>{envKey}</dt>
        <dd>{env?.configured ? (env.enabled ? `Code fixes go to branch ${env.base_branch}` : "Code fixes are off") : "Not set up for this environment"}</dd>
        {env?.app_url && (
          <>
            <dt>App address</dt>
            <dd className="mono">{env.app_url}</dd>
          </>
        )}
      </dl>
      <p className="hint">Only an Admin changes this.</p>
    </>
  );
}
