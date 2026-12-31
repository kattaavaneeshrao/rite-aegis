/* Per-application settings and the "Add an app" checklist (aegisrite-service app/api/v1/app_settings.py). Admins only. */

import { api, del, post, put } from "./client";

export interface AppSetting {
  key: string;
  label: string;
  unit: string;
  help: string;
  low: number;
  high: number;
  /** The server's .env value, used where nothing is overridden. */
  default: number;
  /** Every environment of the product, unless one has its own value. */
  product_value: number | null;
  environment_values: Record<string, number>;
}

export interface AppSettings {
  product: string;
  environments: string[];
  settings: AppSetting[];
}

export type StepStatus = "done" | "missing" | "failing";

export interface ReadinessStep {
  key: string;
  label: string;
  status: StepStatus;
  detail: string;
  /** Where the fix is: apps, map, log_mapping or sdlc. */
  fix: string;
  testable: boolean;
}

export interface Readiness {
  product: string;
  environment: string;
  ready: boolean;
  steps: ReadinessStep[];
}

export interface StepCheck {
  name: string;
  ok: boolean;
  detail: string;
  latency_ms: number;
}

export const appSettingsKey = (product: string) => ["settings", "apps", product] as const;
export const readinessKey = (product: string, env: string) => ["settings", "readiness", product, env] as const;

export const fetchAppSettings = (product: string) => api<AppSettings>(`/api/v1/settings/apps/${product}`);

/** `value` null removes the override; `environment` null is every environment of the product. */
export const saveAppSetting = (product: string, key: string, value: number | null, environment: string | null, reason: string) =>
  put<AppSettings>(`/api/v1/settings/apps/${product}/${key}`, { value, environment, reason });

export const fetchReadiness = (product: string, env: string) =>
  api<Readiness>(`/api/v1/settings/apps/${product}/${env}/readiness`);

export const testStep = (product: string, env: string, step: string) =>
  post<StepCheck[]>(`/api/v1/settings/apps/${product}/${env}/readiness/${step}:test`);

/** The value in force for a scope: the environment's own, else the product's, else the server's. */
export function effectiveOf(s: AppSetting, env: string | null): { value: number; from: "environment" | "product" | "default" } {
  if (env && s.environment_values[env] !== undefined) return { value: s.environment_values[env], from: "environment" };
  if (s.product_value !== null) return { value: s.product_value, from: "product" };
  return { value: s.default, from: "default" };
}

/* The application's code repository and each environment's use of it (app/api/v1/app_settings.py, `.../repository`).
   Any signed-in user reads it; an Admin changes it. Saving an environment registers it with the SDLC service. */

export type CodeHost = "github" | "gitlab" | "bitbucket" | "azure";

export interface RepositoryEnvironment {
  environment: string;
  /** False: nothing is set for this environment yet. */
  configured: boolean;
  enabled: boolean;
  base_branch: string | null;
  app_url: string | null;
  version_url: string | null;
  allow_writes: boolean;
  /** Whether the SDLC service has it; `sdlc_message` says in plain words why not. */
  registered: boolean;
  registered_at: string | null;
  sdlc_message: string | null;
  updated_by: string | null;
  updated_at: string | null;
}

export interface CodeRepositoryInfo {
  product: string;
  configured: boolean;
  /** "app": set in the console; "env": the server's SDLC_REPOSITORIES (GitHub, one branch for every environment). */
  source: "app" | "env" | null;
  provider: CodeHost | null;
  owner: string | null;
  name: string | null;
  host_url: string | null;
  updated_by: string | null;
  updated_at: string | null;
  environments: RepositoryEnvironment[];
}

export interface RepositoryFields {
  provider: CodeHost;
  owner: string;
  name: string;
  host_url: string | null;
}

export interface EnvironmentFields {
  enabled: boolean;
  base_branch: string;
  app_url: string | null;
  version_url: string | null;
  allow_writes: boolean;
}

export const repositoryKey = (product: string) => ["settings", "repository", product] as const;
const repo = (product: string) => `/api/v1/settings/apps/${product}/repository`;

export const fetchRepository = (product: string) => api<CodeRepositoryInfo>(repo(product));

export const saveRepository = (product: string, fields: RepositoryFields, reason: string) =>
  put<CodeRepositoryInfo>(repo(product), { ...fields, reason });

export const saveRepositoryEnvironment = (product: string, env: string, fields: EnvironmentFields, reason: string) =>
  put<CodeRepositoryInfo>(`${repo(product)}/environments/${env}`, { ...fields, reason });

export const registerRepositoryEnvironment = (product: string, env: string) =>
  post<CodeRepositoryInfo>(`${repo(product)}/environments/${env}/register`);

export const removeRepository = (product: string, reason: string) => del<CodeRepositoryInfo>(repo(product), { reason });

/** Ask the SDLC service to check the repository (the values typed, saved or not) and the environment's base branch. */
export const testRepository = (product: string, fields: RepositoryFields, baseBranch: string) =>
  post<StepCheck[]>(`${repo(product)}/test`, { repository: fields, base_branch: baseBranch });
