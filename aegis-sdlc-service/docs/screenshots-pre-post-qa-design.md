# Screenshots for Pre QA and Post QA: a design to agree before it is built

Status: proposal, 16 Nov 2026. Not built. The tester's screenshots (Dev QA) are built: see the README, "Tester, Screenshots".

## What is wanted

| Stage | Screenshot | Proves |
|---|---|---|
| Pre QA | the page on the **deployed** app, before any change | the problem is real, as a user sees it |
| Dev QA (built) | the page of the app built from base and from the change, inside the sandbox | the change fixes the page, before the merge |
| Post QA | the same page on the **deployed** app after the deploy | the fix shipped |

Pre QA and Post QA reach the deployed app today only through `app_request` (HTTP from the worker: GET and HEAD unless the
app profile allows writes, 10 s, 64 KB, the profile's scheme and host only). A screenshot needs a real browser that loads the
page, its scripts, styles and images: many requests, from a process that runs untrusted page code.

## Why it is not built yet

The browser cannot run in the worker: the worker holds the signing key and the code-host credentials, and a browser renders
page code from the app. It belongs in a sandbox container. But every sandbox container has either no network or one of two
fixed ways out (Squid, `CONNECT :443` to the hosts baked into `images/egress/allow-*.txt`: the code hosts, the package
mirrors). The deployed app is neither, may be plain `http`, and may be on an internal network. A screenshot of it needs a new
way out, and that changes the egress design the sandbox was red-teamed against.

## Proposal

1. **A `browse` container kind in sandboxd** (`sandbox/specs.py`), hardened like the others (user 10001, all capabilities
   dropped, read-only root, `/tmp` tmpfs, pids and memory limits). Image: `images/browser` (already built for Dev QA). Its
   only network: a per-run internal network shared with one proxy.
2. **A per-run app proxy.** sandboxd starts a Squid from `images/egress` with an allow-list of exactly one origin, the app
   profile's scheme, host and port, written into the proxy's environment at start (today's `EGRESS_ALLOW` names a baked
   file; this adds a rendered one-line list). Plain `http` is allowed only to that origin and only when the profile's URL is
   `http`. The proxy's own network is the one with a route to the app (`sdlc-outbound`, or an operator-named network for
   internal apps). Proxy and network are removed with the run.
3. **A tool, not a free browser.** Pre QA and Post QA get `app_screenshot(path)`: sandboxd runs `sdlc-screenshot` in a
   `browse` container for that one path, through the proxy, with the profile's `Authorization` value when `--auth-env` is set
   (passed as an extra header for the app's origin only). GET navigations only: no form fills, no clicks, which matches Post
   QA's read-only rule. The tool returns the page's status and title to the model, and stores the PNG like Dev QA's
   (`screenshots` table, a new `stage` column: `pre_qa`, `tester`, `post_qa`).
4. **Same API.** `GET /v1/work-items/{id}/screenshots` lists them all, with the stage; the PNG endpoint is unchanged.

## Questions for the team

- Is a per-run proxy that allows one operator-configured origin an acceptable new way out, given that the origin comes from
  `repo set-app` (an operator), never from the model or the incident?
- Internal apps: which network should the proxy join, and who names it?
- Should Pre QA's screenshot be required evidence (a "reproduced" verdict without one is weaker), or optional like Dev QA's?
- Retention: screenshots can show customer data on a production page. How long are they kept, and are they redacted?
