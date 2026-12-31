/* Where each "Add an app" step is fixed: the place to go, the environment to select first, a plain reason the step
   matters and, where the fix is a command or a setting on the server, the exact text to copy. */

import type { ReadinessStep } from "../api/settings";

export interface StepLink {
  label: string;
  to: string;
  /** Select this application and environment before going (the page reads the selection, not the address). */
  scoped: boolean;
}

export interface StepGuide {
  why: string;
  main: StepLink;
  /** Further places that help with the same step. */
  more: StepLink[];
  command: { text: string; note: string } | null;
  /** A small print line, for what is only the fallback. */
  footnote?: string;
}

const action = (s: ReadinessStep) => (s.status === "done" ? "Open" : s.status === "failing" ? "Fix" : "Set up");

export function guideFor(s: ReadinessStep, product: string, env?: string): StepGuide {
  const a = action(s);
  const mapAt = (select?: string): StepLink => ({ label: a, to: select ? `/map?select=${select}` : "/map", scoped: true });
  const apps = `/apps#app-${product}`;
  switch (s.key) {
    case "product":
      return { why: "Aegis only watches applications it has been told about.", main: { label: a, to: apps, scoped: false }, more: [], command: null };
    case "loki":
      return { why: "Without Loki, Aegis has no logs to read, so nothing can be detected here.", main: mapAt("loki"), more: [], command: null };
    case "log_mapping":
      return {
        why: "The mapping tells Aegis which log fields are the service, the level and the message.",
        main: { label: a, to: "/catalog/log-mapping", scoped: true },
        more: [],
        command: null,
      };
    case "components":
      return {
        why: "Aegis probes each address to tell a service that is down from one that is only quiet.",
        main: mapAt(),
        more: [{ label: "See probes", to: "/health/services", scoped: true }],
        command: null,
      };
    case "database":
      return { why: "A read-only login lets Aegis check the database without being able to change it.", main: mapAt("database"), more: [], command: null };
    case "sdlc": {
      const noService = /service is not configured/i.test(s.detail);
      const noUrl = /no app url/i.test(s.detail);
      // The repository, its branch and the app address are set in the environment's Code repository section.
      const section: StepLink = {
        label: a,
        to: env ? `/apps/${product}/${env}#code-repository` : apps,
        scoped: false,
      };
      return {
        why: "Code fixes need a repository to open a change in and an app address to test the change against.",
        main: noService ? { label: a, to: "/settings/integrations", scoped: true } : section,
        more: noUrl ? [{ label: "Map", to: "/map?select=app", scoped: true }] : [],
        command: noService ? { text: "SDLC_SERVICE_URL=<address of the SDLC service>", note: "Set on the Aegis service, then restart it." } : null,
        footnote: noService
          ? undefined
          : `Without a setting here the server's SDLC_REPOSITORIES (for example {"${product}":{"owner":"<owner>","name":"<repository>"}}, GitHub only) is used.`,
      };
    }
    case "notifications":
      return { why: "Teams or Email is how people hear about an incident and are asked to approve a fix.", main: mapAt("teams"), more: [], command: null };
    default:
      return { why: "", main: { label: a, to: "/apps", scoped: false }, more: [], command: null };
  }
}
