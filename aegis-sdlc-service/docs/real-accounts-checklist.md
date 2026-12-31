# Testing the code hosts on real accounts

The GitHub path is tested end to end. GitLab, Bitbucket Cloud and Azure DevOps are tested only against fake servers.
Use one **test** repository per host (never a production one) with a tiny app that has a known bug, like
`e2e/demo-app`. Do one host at a time.

## 1. What each host needs

| Host | Token | Scopes / permissions | Webhook |
|---|---|---|---|
| GitLab (gitlab.com or self-managed) | Project access token (role Maintainer) | `api`, `read_repository`, `write_repository` | Project > Settings > Webhooks: URL `https://<sdlc>/v1/webhooks/gitlab`, secret = `SDLC_GITLAB_WEBHOOK_SECRET`, events: Merge request, Pipeline |
| Bitbucket Cloud | Repository access token | Repositories: read + write; Pull requests: read + write; Pipelines: read | Repository settings > Webhooks: URL `https://<sdlc>/v1/webhooks/bitbucket`, secret = `SDLC_BITBUCKET_WEBHOOK_SECRET`, triggers: Pull request (created, updated, merged, declined), Build status |
| Azure DevOps | Personal access token | Code: read & write; Build: read; Pull request threads: read & write | Project settings > Service hooks > Web Hooks: URL `https://<sdlc>/v1/webhooks/azure`, basic auth = `SDLC_AZURE_WEBHOOK_USER` / `SDLC_AZURE_WEBHOOK_PASSWORD`, events: Pull request merged, Pull request updated, Build completed |

Put the token in the SDLC service's environment (`SDLC_GITLAB_TOKEN`, `SDLC_BITBUCKET_TOKEN`, `SDLC_AZURE_DEVOPS_TOKEN`,
or the per-repository variable named in the repository settings). Add the host to `SDLC_SANDBOX_GIT_HOSTS`
(`gitlab.com` or your GitLab host, `bitbucket.org`, `dev.azure.com`) on both the worker and sandboxd. Never paste tokens into chat or tickets.

## 2. Register the repository

```bash
aegis-sdlc repo add <client> <owner> <name> main --provider gitlab --host-url https://gitlab.com
aegis-sdlc repo set-source <client> <owner> <name> https://gitlab.com/<owner>/<name>
aegis-sdlc repo set-app <client> <owner> <name> --url https://<test-app> --version-url https://<test-app>/version
```

Bitbucket: `--provider bitbucket` (owner = workspace). Azure DevOps: `--provider azure`, owner = `<org>/<project>`,
name = the repository, source `https://dev.azure.com/<org>/<project>/_git/<repo>`.

## 3. Run one incident and check each step

| Step | What to look for |
|---|---|
| Clone | The work item reaches PLANNING (the sandbox could clone with the token) |
| PR | The PR/MR opens on the host, labelled/described, with the "AI-generated" note |
| CI | The host's pipeline runs on the PR; the work item moves on when it is green |
| Webhook | Host's webhook log shows 2xx deliveries; a second delivery of the same event is ignored |
| Merge | A person merges on the host; the work item moves to DEPLOYING within a minute |
| Deploy check | CI green on the merge commit and `/version` shows it |
| Post QA | RESOLVED, and Aegis starts the 7-day watch |
| Revert | "Revert PR" in Aegis opens a revert PR on GitLab and Azure DevOps (Bitbucket answers "not supported") |
| Wrong token | Remove the token: the work item fails with a clear reason, and nothing is pushed |

Write down for each host: pass/fail per row, the work item id, and anything odd. Report back and fix before using the
host for a real application.
