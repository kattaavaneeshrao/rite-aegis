# aegis-sdlc: the SDLC Service (the Coding agent)

Turns a code fix a person approved in Aegis into a tested GitHub pull request, and stops when CI on the branch is green. A person
reviews in Aegis and merges on GitHub; the service never merges. After the merge it checks the deployed app and verifies it (Post QA).
Aegis reaches it only through its API and signed events.

**Status (11 Nov 2026).** The v5 flow is built (see `docs/v5-plan.md`): Pre QA, Planner, Coding agent, Dev QA, security scan, Code
reviewer, PR agent, Deployment checker and Post QA. The GitHub App adapter is written and unit-tested but has not been run against
GitHub yet. One full run (incident, approval, agents, pull request, merge, Verify) passed on the earlier QA flow, against Aegis on
Qwen 3.6 with a local Git host. It is not deployed to a server yet.

**Related repositories**
- [SDLC---PublicAPI](https://github.com/RiteProductsPlatform/SDLC---PublicAPI): the public contract and a small client kit for
  calling this service. The contract is `contracts/sdlc-service.v1.yaml` here as well (a copy the tests use; keep the two identical).
- `aegisrite-service` (branch `feature/sdlc-aegis-integration`) and `aegisrite-web` (branch `feature/sdlc-code-tab`): the Aegis side,
  that is the approval check, the work context, the model gateway and the console's Code tab.

## Where things are

The layout follows aegisrite-service's backend (`docs/agents/how-we-build-agents.md` there): one package per agent, every
prompt in its own file, and the same layers. Everything is under `src/aegis_sdlc/`.

| Path | What it holds |
|---|---|
| `main.py`, `celery_app.py`, `cli.py` | Entry points: the API app, the Celery app, the `aegis-sdlc` command |
| `api/` (`v1/` routes) | The signed HTTP API and the code-host webhooks |
| `agents/` | The nine agents, one package each. Model agents: `pre_qa`, `planner`, `coder`, `reviewer`, `post_qa`. No model: `dev_qa` (tester), `security_scan`, `pull_request`, `deploy_check` |
| `ai/` | What the model agents share: the turn loop, the LLM gateway client, tools, prompt scaffolding, untrusted-text handling |
| `prompts/` | Every prompt file, one folder per agent (`<agent>/<agent>.vN.md`), the preamble in `shared/`. Never edited in place: a change is a new `vN` file |
| `pipeline/` | The work item's lifecycle: the state machine, the scheduled tick, stage runs and which agent runs each stage |
| `services/` | Intake, stop and resume, client actions, the event outbox and its delivery, the step log and sub ledger |
| `integrations/` | Client products (`clients/`), Aegis's own services (`aegis/`: work context, knowledge base), the code hosts (`code_hosts/`), the deployed app |
| `core/`, `models/`, `schemas/`, `repositories/`, `db/` | Settings, database engine and shared types; the tables; API schemas; data access; the Alembic migrations |
| `tasks/`, `sandbox/`, `workspace/`, `security/` | Celery jobs; sandboxd and its client; the workspace tools and policy; token signing and checking |

## How an item moves

The statuses below are the v5 flow's order. With the AI Supervisor (the default, see "The AI Supervisor and the Dev team"
below) the same statuses, events and limits apply, but the Supervisor chooses which agent runs next, within the gates.

`RECEIVED` -> intake -> `ACCEPTED` (queued) -> `PRE_QA` (Pre QA reproduces the problem) -> `PLANNING` (Planner) -> `CODING`
(Coding agent) -> `TESTING` (Dev QA) -> `SCANNING` (security scan) -> `REVIEWING` (Code reviewer) -> `PR_OPEN` (PR agent opens the
pull request, then waits for CI) -> `DONE` (CI green) -> `MERGED` (a person merged it on GitHub) -> `DEPLOYING` (Deployment checker)
-> `POST_QA` (Post QA tests the deployed app) -> `RESOLVED`.

- **Pre QA** reproduced the problem in the code: planning starts. Reproduced, but the environment is at fault: `ENVIRONMENT_ISSUE`
  until a person confirms the fix with `POST /v1/work-items/{id}/environment-resolved`, which ends the item as `CLOSED` (`reason`
  `environment_resolved`). Not reproduced: the item ends as `NOT_REPRODUCIBLE`, but never when the deployed app is **down**: Pre QA
  first probes the app, and a completely unreachable one is diagnosed by starting the deployed commit in the sandbox (see
  "App down" below).
- A failing test, scan, review or CI run, or a reviewer's requested changes, sends the item back to `CODING` (at most
  `SDLC_MAX_ROUNDS` rounds, then `FAILED` `rounds_exhausted`). A pull request closed without a merge ends the item as `CLOSED`.
- **Deployment checker**: CI must be green on the merge commit and the app must show that commit (its version URL when one is set,
  else its URL must answer 2xx). The check repeats every `SDLC_DEPLOY_POLL_SECONDS` until `SDLC_DEPLOY_TIMEOUT_SECONDS` after the first
  check, then fails with `deploy_not_confirmed`; it fails at once when CI is red or the repository has no app profile. The reason is
  in `detail`.
- **Post QA** that does not verify the app plans the item again (`post_qa_failed`, counted in the summary as `post_qa_failures`).
  That is one retry: a second failure fails the item with `post_qa_retry_exhausted`. `RESOLVED` starts Aegis's 7-day watch; this
  service does not watch after it.
- A stage can pause the item in `NEEDS_INFO` until the client answers. `CANCELLED` and `FAILED` end it early.

Every move into a stage is queued first (`next_status`) and only `admit` starts it. `admit` holds at most
`SDLC_CONCURRENT_WORK_ITEMS` items in the working statuses (`PRE_QA`, `PLANNING` to `REVIEWING`, `POST_QA`); an item moving between
working statuses keeps its slot, while `DEPLOYING` and `ENVIRONMENT_ISSUE` hold none. Each decision is one transaction (state change,
step-log entry, outbox events), and tasks are dispatched only after the commit.

## Stop and resume

`aegis-sdlc stop --reason TEXT --by NAME` pauses all work; `aegis-sdlc resume --by NAME` continues. `aegis-sdlc client stop|resume`
does the same for one client. A stop pauses admission only: stages already running finish and their results are applied, but the
next step waits (the item keeps its `next_status`). Intake, answers, cancels and Git signals are still recorded. Every change is a
step-log entry, and resuming wakes `admit`.

## Scheduled tick

`beat` runs `orchestrator.tick` every 60 s. Each check is its own transaction and safe to repeat:

1. items still `RECEIVED` 600 s after their last `intake.check` was sent get it again (longer than the task's own retry chain, so an
   outage of the client is not met with overlapping chains);
2. stage runs still `dispatched` 300 s after they were last sent get `stages.run` again, at most once per 300 s;
3. runs `running` past their deadline (`SDLC_STAGE_TIMEOUT_SECONDS`) count as an `error` (`timeout`): retried once, then `FAILED`
   `stage_error`;
4. a `NEEDS_INFO` question unanswered for `SDLC_NEEDS_INFO_REMIND_HOURS` since the last reminder is sent again (`needs_info` with
   `reminder: true`); after `SDLC_NEEDS_INFO_TIMEOUT_HOURS` the item fails with `no_answer`;
5. a published `PR_OPEN` item with no CI result for `SDLC_CI_TIMEOUT_HOURS` fails with `ci_timeout`;
6. `admit` runs, picking up anything a lost dispatch left queued.

## The AI Supervisor and the Dev team (LangGraph)

With `SDLC_ORCHESTRATOR=graph` (the default) no code chooses the next step: the **Supervisor** (an AI agent, Aegis key
`sdlc_supervisor`) decides every step of a work item, following the business rules in `prompts/supervisor/rules.md`. The
statuses, events and API are the ones above, so Aegis and the console see no difference. `SDLC_ORCHESTRATOR=pipeline` is the off
switch: the v5 flow above decides again; items in flight carry on, and signals a graph had not taken yet are handed over to it.

```
stages.run / graph.resume  (one Celery task per burst; a per-item lock keeps two workers off one graph)
└─ work item graph, thread = work item id, checkpointed in PostgreSQL after every step
   Supervisor (AI) ─► Pre QA | Planner | Dev team | Security scan | Code reviewer | PR agent | Deployment checker | Post QA
       ▲              | ask a person | wait | finish
       └──────────── every result comes back to the Supervisor ────────────┘
   Dev team (subgraph): Dev Lead (AI, `sdlc_dev_lead`) ─► Coder ─► Dev Lead ─► Dev QA ─► Dev Lead ─► the team's result
```

| Where | What |
|---|---|
| `supervisor/` | The Supervisor's model call, its decision (`run` a target, `ask_person`, `wait` for `answer`/`ci`/`merge`/`change_request`/`pr_closed`, `finish` with an end reason) and the gates |
| `dev_team/` | The Dev Lead: `run_coder`, `run_dev_qa`, `ready_for_review` (only after Dev QA passed the latest change), `needs_replan`, `needs_info`, `failed`; rules in `prompts/dev_lead/rules.md` |
| `graph/` | The graph (`flow.py`), its state, the runner, signals and the inbox, writing decisions on the work item (`project.py`), recovery, checkpoint retention, the hand-over from the v5 flow |
| `ai/graph_loop.py` | The agent turn loop as a checkpointed graph: each agent run has its own private thread and continues at its last turn after a crash |

**Rules files.** `prompts/supervisor/rules.md` and `prompts/dev_lead/rules.md` are plain language, edited by the people who own
the process. Every decision records the rule it applied and the rules file's sha256 in the step log.

**Gates** (`supervisor/gates.py`) are refusals, not routes: a decision that breaks one is sent back to the model with the reason.
A pull request is opened only for a change that passed every check of `SDLC_REQUIRED_BEFORE_PR` on its latest version; the
deployment check runs only after a person merged the pull request of the latest change, and Post QA only after the deployment of
that change was confirmed; an item ends `resolved` only after Post QA verified it (`closed`, `not_reproducible` and
`environment_issue` likewise need what proves them; `failed` is always allowed).

**Hard limits** (the item fails with the named reason): 3 rework rounds (`SDLC_MAX_ROUNDS`; a round is one Dev team run the
Supervisor started), `SDLC_MAX_CODER_RUNS_PER_ROUND` Coder runs in one round (crashed ones count), `SDLC_MAX_ITEM_TOKENS` model
tokens, `SDLC_MAX_DECISIONS_PER_ITEM` decisions, `SDLC_MAX_AGENT_REPEATS` runs of one agent without a new change (the deployment
check is exempt), `SDLC_STALLED_DAYS` with nothing happening, and `SDLC_DECIDER_GIVE_UP_HOURS` without a decision. When the
Supervisor's or the Dev Lead's model gives no valid decision after 3 tries the item pauses (there is no programmed fallback) and
the tick asks again.

**Signals and waits.** CI results, merges, closed pull requests, change requests, answers and timeouts go to the item's inbox
(`item_inbox`) and wake its graph (`graph.resume`); the Supervisor reads them at its next decision. A cancel and "the environment
is fixed" are written at once. A waiting item holds no worker and no slot. The tick also wakes graphs at the time a decision set
(`work_items.wake_at`) and graphs with a signal left untaken for 120 s.

**Memory.** LangGraph checkpoints (one thread per work item, one per agent run) are deleted `SDLC_CHECKPOINT_RETENTION_DAYS`
after the item ended; the step log and sub ledger stay. When an item ends, the Supervisor may leave a one-sentence lesson for
the repository or the incident (`supervisor_memory`), read when later items start.

**Operator commands.** `aegis-sdlc item checkpoints <id>` (the graph's saved steps, read only), `aegis-sdlc lessons list
[--repository owner/name | --incident ID]` and `lessons delete <id>`, `aegis-sdlc tokens --since YYYY-MM-DD` (model tokens by client,
repository, agent and model; no prices, models and prices are configured in Aegis).

## Logs and metrics

The API, the workers and beat write one JSON object per line to stderr (`SDLC_LOG_FORMAT=json`; `text` for a person at a
terminal): time, level, logger, message, the record's context, and what is bound for the request or task: `request_id` on API
requests (the caller's `X-Request-ID` when it is 8 to 64 plain characters, else a new one; sent back in the response header),
`work_item_id` and `stage_run_id` in graph runs. The CLI prints warnings and errors only, as text.

`GET /metrics` serves Prometheus gauges read from the database (so every API process reports the same figures): work items by
status, stage runs by stage and status, decisions by decider, failed items by reason, items waiting for a decider, untaken inbox
signals, undelivered events and parked events.

**Parked events.** An event the client's webhook keeps refusing is retried with a growing pause (up to an hour). When the oldest
undelivered event of a work item has failed for 72 hours or 50 attempts, all of that item's undelivered events are **parked**: the
sweep stops trying them (later events of the item wait behind them, so the order holds), an error is logged and
`sdlc_events_parked` counts them; other items' events keep flowing. Once the client is back, an operator lists them with
`aegis-sdlc events parked` and sends them again, in order, with `aegis-sdlc events replay <work item id>`. It is for the operators' scraper: the Public API gateway does not forward it, so do not expose
the service's port beyond the private network.

**Celery limits.** A stage run's task may take `stage_timeout + 6 × llm_timeout + graph_lock_timeout + 60` seconds (the agent and
up to 3 tries of the decision before and after it). Celery's hard time limit is that plus 300 s, and Redis's visibility timeout is
that plus 600 s, so a task still running is never handed to a second worker.

## Git host signals (for the GitHub adapter)

`aegis_sdlc.pipeline.signals.record_git_signal(factory, repository_id=, pr_number=, signal=, settings=, dispatcher=)` applies a
`CiResult`, `PrMerged` or `PrClosed` to the item that opened that pull request; a pull request we did not open is ignored.

## GitHub App

Story 08b. The publisher uses `aegis_sdlc.integrations.code_hosts.github.GitHubMergeRequests` when the App is configured (`SDLC_GITHUB_APP_ID` and
`SDLC_GITHUB_APP_PRIVATE_KEY_FILE`). Without it, local and test runs use the no-op host and production refuses to publish
(`stage_not_built`). Status: code complete, **untested** against GitHub.

**Create the App** (organisation settings, GitHub Apps): one App for the deployment, installed on each repository the service may use.

- Repository permissions, nothing else: Contents *read and write* (push the branch), Pull requests *read and write* (open, label,
  comment, read merge state), Checks *read*, Commit statuses *read* (CI is read from check runs and statuses), Metadata *read*.
  No Administration, Workflows, Issues or Actions permission.
- Subscribe to events: Check run, Check suite, Status, Pull request, Pull request review.
- Webhook URL: `https://<public host>/v1/github/webhook` of `sdlc-api` (compose binds its port to localhost; expose it through your
  proxy). Webhook secret: at least 16 characters, the same as `SDLC_GITHUB_WEBHOOK_SECRET`. Without a secret the endpoint answers
  404 and the poller is the only source.
- Generate a private key (PEM) and put it in `.secrets/sdlc/` (for example `github-app.pem`); set
  `SDLC_GITHUB_APP_PRIVATE_KEY_FILE=/run/secrets/sdlc/github-app.pem`. Compose mounts that folder read-only into the service
  containers (only the worker uses the key). Never put the key or the secret in the repository.
- On every connected repository, **protect the base branch** (require a pull request and a review). Contents write would let the
  token merge into an unprotected branch; the service has no merge call, and checks that the base is protected at every publish
  (`SDLC_GITHUB_REQUIRE_PROTECTED_BASE`; otherwise `base_not_protected`). `aegis-sdlc repo github-check OWNER NAME --base-branch main`
  shows the installation, a token issue and the protection state (it prints no token).
- Register the repository with `aegis-sdlc repo add` and `repo set-source` as before.

**Tokens.** The App JWT (RS256, 9 minutes) is signed in the worker from the key file. A repository's installation is looked up and
cached. The installation token is requested for that one repository with only the permissions above; the answer is refused if it is
wider (more repositories or permissions, or a life over one hour). It is cached in memory, renewed 5 minutes before it ends, and
never written to disk, a step log, an event or an exception. It never enters a workspace or an agent: sandboxd gets it for the clone
of a private repository and for the push, in the environment of that one git command (`GIT_ASKPASS`), and redacts it from errors.

**Publishing.** sandboxd builds the commit from the base commit plus exactly the files of the reviewed diff (a scratch index; the rest
of the work tree cannot leave), on top of the item's last published commit for a later round, and pushes it without force to
`aegis/<incident>-<id>`. A branch outside `aegis/`, the base branch, or a remote tip this item did not publish is refused. The pull
request is opened (draft per `SDLC_GITHUB_DRAFT_PR`), labelled (`SDLC_GITHUB_PR_LABELS`) and linked to the incident in its footer; a
later round updates its text and adds a comment. Reviewer findings travel in the pull-request text; no inline review comments are
posted in version 1.

**CI, merge and close.** Webhooks and the poller are only prompts: both call `git.sync.sync_pull_request`, which reads the pull
request and CI back from GitHub. Mapping: `check_run` / `check_suite` / `status` read CI for that commit (step notes `ci_running`,
`ci_green`, `ci_red`; a result is a `CiResult` signal, so green gives `done` and red gives `rework`); `pull_request` closed and merged
gives `PrMerged` (event `merged`), closed gives `PrClosed` (event `closed`); `synchronize` and `reopened` make it re-read (a push by
someone else shows as `head_moved`); `pull_request_review` gives notes `in_review` / `changes_requested`, and a rework round only if
`SDLC_GITHUB_REVIEW_TRIGGERS_REWORK` is on and the reviewer is an owner, member or collaborator. The notes are `step` events (stage
`publisher`), so the contract has no new event type.

**Stale CI.** `Published` carries the commit the branch is at; the item stores it as `head_sha`. CI is read only for that commit, a
webhook for any other commit is ignored, and a `CiResult` whose `head_sha` differs from the item's is ignored by the state machine.

**Webhook safety.** The signature is checked over the raw body in constant time before anything else; body at most 2 MB; unknown
repositories (not registered and allowed, or another installation) get 403; a delivery id seen before (table `github_deliveries`,
kept 7 days) is acknowledged and not handled twice; the work is queued and the answer is sent at once.

**Polling.** `beat` runs `github.poll` every minute: each watched pull request (`PR_OPEN`, `DONE`) is read every
`SDLC_GITHUB_POLL_SECONDS` (60) when its host has no webhook configured, or every `SDLC_GITHUB_POLL_SAFETY_SECONDS` (900) when it
has (the rule is per host: a GitLab webhook does not slow the polling of Bitbucket pull requests). A short rate
limit or `Retry-After` is waited out (up to `SDLC_GITHUB_RATE_LIMIT_MAX_WAIT_SECONDS`); a longer one ends the pass and the unread items
are due again. Webhook tasks retry with a delay on a rate limit or a GitHub outage.

**Test with a test repo later:** install the App on it, protect `main`, run `repo github-check`, add the repository and its source, send
a work item; check the branch and pull request, the CI notes in the Code tab, then merge or close the pull request on GitHub. The
test repo needs a CI workflow (a repository with no CI never turns green and ends in `ci_timeout`). GitHub Enterprise: set
`SDLC_GITHUB_API_URL`; the workspace clone and push still use `github.com` (sandbox URL check and egress allow-list) in version 1.

## Code host per repository (GitHub, GitLab, Bitbucket Cloud or Azure DevOps)

Each repository has a provider: `repositories.provider` (`github`, the default, `gitlab`, `bitbucket` or `azure`) and, for the other
three, `repositories.host_url` (`https://gitlab.com` unless self-managed, `https://bitbucket.org`, `https://dev.azure.com`). The publisher, the poller and the deployment checker pick the adapter per repository
(`aegis_sdlc.integrations.code_hosts.provider`: `CodeHosts`, `RoutingMergeRequests`). GitHub behaves exactly as described above.

A host URL is `https` only, and the host gets the service's token (API calls, clone, push), so only `https://gitlab.com`,
`https://dev.azure.com` and the self-managed hosts an operator lists in `SDLC_CODE_HOST_URLS` (comma-separated
`https://<host>[:port]`) are accepted, from the CLI and the API alike; a repository stored with another host gets no client.

```
aegis-sdlc repo add CLIENT OWNER NAME main --provider gitlab [--host-url https://git.example.com]
aegis-sdlc repo add CLIENT WORKSPACE REPO main --provider bitbucket
aegis-sdlc repo add CLIENT ORG/PROJECT REPO main --provider azure [--host-url https://dev.azure.com]
aegis-sdlc repo set-source CLIENT OWNER NAME https://gitlab.com/OWNER/NAME
```

How a repository is named (the work item's `repository.owner` and `repository.name`, and the `repo add` arguments):

| provider | `owner` | `name` | full name | set-source URL |
|---|---|---|---|---|
| `github` | the account | the repository | `acme/shop` | `https://github.com/acme/shop` |
| `gitlab` | the group, subgroups as `group/sub` | the project | `group/sub/shop` | `https://gitlab.com/group/sub/shop` |
| `bitbucket` | the workspace | the repository slug | `ws/shop` | `https://bitbucket.org/ws/shop` |
| `azure` | `organization/project` | the repository | `org/project/shop` | `https://dev.azure.com/org/project/_git/shop` |

A work item's `repository.host` is `github`, `gitlab`, `bitbucket` or `azure` and must be the provider the repository was registered
with: a request that names another host is rejected as `repository_not_allowed`. The contract's owner pattern allows `/` path
segments (each host narrows it: a GitHub owner has none, a Bitbucket owner none, an Azure owner exactly one). Azure DevOps project
names with spaces are not supported.

**GitLab setup.**

- Create a **project or group access token** with the scopes `api`, `read_repository` and `write_repository` and the role Developer
  (not Maintainer: the token must not be able to merge into the protected branch). Give it a short expiry. GitLab tokens do not
  rotate by themselves: renew them before they expire.
- Hand it to the service in an environment variable (never a file in the repository): `SDLC_GITLAB_TOKEN_<OWNER>_<NAME>` for one
  repository (upper case, every character that is not a letter or digit becomes `_`, for example `SDLC_GITLAB_TOKEN_ACME_SHOP`),
  else the service-wide `SDLC_GITLAB_TOKEN`. It is sent only as the `PRIVATE-TOKEN` header and to the sandbox for the one git command
  (`GIT_ASKPASS`, user `oauth2`); it is never logged, stored or shown to an agent, and error text has it removed.
- Protect the target branch (Settings, Repository, Protected branches) so that Developers cannot push or merge: the publisher refuses
  with `base_not_protected` otherwise (`SDLC_GITLAB_REQUIRE_PROTECTED_BASE`).
- Clones and pushes go only to hosts that are listed: set `SDLC_SANDBOX_GIT_HOSTS=gitlab.com` (comma-separated, add
  `git.example.com` for a self-managed one; `host:port` if it has one) in the environment of **both the worker and sandboxd** (each
  validates the URL), and add the host to `images/egress/allow-ws.txt`. Unset, only github.com is allowed.
- Other settings: `SDLC_GITLAB_DRAFT_MR`, `SDLC_GITLAB_REMOVE_SOURCE_BRANCH` (default on), `SDLC_GITLAB_HTTP_TIMEOUT_SECONDS`,
  `SDLC_GITLAB_RATE_LIMIT_MAX_WAIT_SECONDS`. The commit author is the GitHub one (`SDLC_GITHUB_COMMIT_AUTHOR_NAME`, `..._EMAIL`).

**What is mapped.** A merge request is a pull request (its `iid` is the number). `merged` is the state `merged`; the merge commit is
`merge_commit_sha`, else `squash_commit_sha`, else (a fast-forward merge) the branch head. CI for a commit is the newest pipeline of
each source plus the latest commit status of each job: any failed or canceled one is `red`, any unfinished (also `manual`) is
`running`, otherwise `green`. A 401 is refused as `token_invalid`, a 404 on the project as `project_not_accessible`, a 429 waits out a
short `Retry-After` and otherwise ends the poll pass, like the GitHub rate limit.

**Webhooks.** Without one the poller is the only source of merge request state and CI for GitLab (every
`SDLC_GITHUB_POLL_SECONDS`), so a merge or a red pipeline is seen up to a minute late; see "Webhooks for GitLab, Bitbucket Cloud and
Azure DevOps" below to get it at once. A review on GitLab is not read by the poller; "changes requested" rework is GitHub only.

### Bitbucket Cloud

- Create a **repository, project or workspace access token** with the scopes `repository`, `repository:write`, `pullrequest` and
  `pullrequest:write` (not admin). Hand it to the service as `SDLC_BITBUCKET_TOKEN_<OWNER>_<NAME>` for one repository (upper case,
  other characters `_`, for example `SDLC_BITBUCKET_TOKEN_ACME_SHOP`), else the service-wide `SDLC_BITBUCKET_TOKEN`. It is sent only as
  `Authorization: Bearer`; the sandbox gets it for the one git command (user `x-token-auth`). Same hygiene as GitLab: never logged.
- Add a **branch restriction** on the target branch (Repository settings, Branch restrictions: "Prevent changes without a pull
  request" or a push/merge restriction, by name or by the branching model) and keep the token off its exempt list; the publisher
  refuses with `base_not_protected` otherwise (`SDLC_BITBUCKET_REQUIRE_PROTECTED_BASE`).
- Set `SDLC_SANDBOX_GIT_HOSTS=bitbucket.org` in the environment of **both the worker and sandboxd** and add `bitbucket.org` to
  `images/egress/allow-ws.txt` (the API host `api.bitbucket.org` is called by the service, not from the sandbox).
- Other settings: `SDLC_BITBUCKET_DRAFT_PR`, `SDLC_BITBUCKET_CLOSE_SOURCE_BRANCH` (default on), `SDLC_BITBUCKET_HTTP_TIMEOUT_SECONDS`,
  `SDLC_BITBUCKET_RATE_LIMIT_MAX_WAIT_SECONDS`.
- **What is mapped.** `merged` is state `MERGED` (merge commit from `merge_commit`, who merged from `closed_by`); `DECLINED` and
  `SUPERSEDED` are closed. CI is the build statuses of the commit (Pipelines and other tools post them): `FAILED` or `STOPPED` is
  `red`, `INPROGRESS` is `running`, otherwise `green`. Bitbucket shows 12-character hashes: they are resolved to full hashes.
  **Labels are not supported by Bitbucket pull requests**: they are written as a last line `labels: a, b` of the description.
  Bitbucket Server / Data Center is not supported.

### Azure DevOps (Azure Repos)

- Create a **personal access token** with the scopes Code (Read & write) and Build (Read) for a user that is **not** allowed to
  bypass branch policies or contribute to the target branch directly. Hand it to the service as
  `SDLC_AZURE_DEVOPS_TOKEN_<OWNER>_<NAME>` (owner is `organization/project`: `SDLC_AZURE_DEVOPS_TOKEN_ACME_WEB_SHOP`), else the
  service-wide `SDLC_AZURE_DEVOPS_TOKEN`. It is sent only as HTTP Basic (`:PAT`, base64); the sandbox gets it as the git password
  through askpass (user `pat`). Azure answers a bad PAT with 401 or with a 203 sign-in page: both are `token_invalid`. PATs expire:
  renew them.
- Add a **branch policy** on the target branch (for example minimum number of reviewers); the publisher refuses with
  `base_not_protected` when no enabled, blocking policy applies to it (`SDLC_AZURE_DEVOPS_REQUIRE_BRANCH_POLICY`).
- Set `SDLC_SANDBOX_GIT_HOSTS=dev.azure.com` in the environment of **both the worker and sandboxd** and add `dev.azure.com` to
  `images/egress/allow-ws.txt`. `--host-url` is only for another host of Azure DevOps Services; the on-premises Azure DevOps Server
  has another URL layout and is not supported.
- Other settings: `SDLC_AZURE_DEVOPS_DRAFT_PR`, `SDLC_AZURE_DEVOPS_DELETE_SOURCE_BRANCH` (default on; offered when the pull request is
  completed), `SDLC_AZURE_DEVOPS_HTTP_TIMEOUT_SECONDS`, `SDLC_AZURE_DEVOPS_RATE_LIMIT_MAX_WAIT_SECONDS`.
- **What is mapped.** A pull request's `pullRequestId` is the number; `merged` is status `completed` (merge commit from
  `lastMergeCommit`, who merged from `closedBy`); `abandoned` is closed. Labels are real (tags). The description is cut at 4000
  characters (Azure's limit). CI is the commit statuses plus the newest build of each definition for the commit (a build counts when
  its source version is the commit or it validated a pull request with that source commit; the newest 200 builds are read):
  `failed`, `error`, a failed, canceled or partially succeeded build is `red`, anything unfinished `running`, otherwise `green`.

Both new hosts share the GitLab limits: webhooks are optional (see below; without them the poller reads state and CI, every
`SDLC_GITHUB_POLL_SECONDS`), no review state is polled, and a 429 waits out a short `Retry-After`, otherwise it ends the poll pass. A 404 on the repository is
`project_not_accessible`. Migration `0010_more_git_providers` widens the provider check constraint and adds `work_items.repo_host`.

### Webhooks for GitLab, Bitbucket Cloud and Azure DevOps

Each host has a receiver like GitHub's: `POST /v1/webhooks/gitlab`, `/v1/webhooks/bitbucket` and `/v1/webhooks/azure` on `sdlc-api`
(expose it through your proxy). A receiver answers 404 until its secret is set, and every delivery is checked before anything else
(constant-time): a missing or wrong secret is 401. Like GitHub's, a delivery is only a prompt: the service reads the merge request and
CI back from the host's API (`git.sync.sync_pull_request`), so the signals are the same (`PrMerged`, `PrClosed`, `CiResult`) and a
forged delivery can at most cause one extra read. A delivery for a repository that is not registered (and allowed) for that host, an
event the service does nothing for and a repeated delivery are answered 200 (`ignored` / `duplicate`), not an error, because GitLab
and Azure DevOps switch a hook off after repeated failures. Delivery ids are kept 7 days in `github_deliveries` (column `provider`,
migration `0011_host_webhooks`; the host's delivery id, else a hash of the body, prefixed with the host).

| Host | Add the webhook at | Events | Secret |
|---|---|---|---|
| GitLab | project, Settings, Webhooks: URL `https://<public host>/v1/webhooks/gitlab` | Merge request events, Pipeline events, Comments | "Secret token" = `SDLC_GITLAB_WEBHOOK_SECRET` (at least 16 characters), sent as `X-Gitlab-Token` |
| Bitbucket Cloud | repository, Repository settings, Webhooks: URL `https://<public host>/v1/webhooks/bitbucket` | Pull request: Updated, Approved, Changes request created, Merged, Declined, Comment created. Repository: Commit status created and updated | "Secret" = `SDLC_BITBUCKET_WEBHOOK_SECRET` (at least 16 characters); Bitbucket signs the body as `X-Hub-Signature: sha256=<hmac>` |
| Azure DevOps | project, Project settings, Service hooks, Web Hooks: URL `https://<public host>/v1/webhooks/azure` | Pull request updated, Pull request merge attempted (merged), Pull request commented on, Build completed | Basic authentication username `SDLC_AZURE_WEBHOOK_USER`, password `SDLC_AZURE_WEBHOOK_PASSWORD` (at least 16 characters) |

For Azure DevOps, create one subscription per event type, with the repository filter set when the project has more than the registered
repositories, and keep the resource version at its default. One hook may cover several repositories; the service ignores the rest.

**Mapping.** GitLab `Merge Request Hook` (merge, close, reopen, an update that moved the branch, approved), `Pipeline Hook` (CI for
`object_attributes.sha`) and `Note Hook` on a merge request; Bitbucket `pullrequest:fulfilled` / `rejected` / `updated` /
`approved` / `changes_request_created` / `comment_created` and `repo:commit_status_created` / `updated`; Azure DevOps
`git.pullrequest.merged` / `updated`, `ms.vss-code.git-pullrequest-comment-event` and `build.complete` (for a pull request build the
source commit, not the merge commit). A merge gives `PrMerged` (with who merged it, read from the host) and a close without merge
`PrClosed`; a pipeline or build for the item's current head gives `ci_running` / `ci_green` / `ci_red` notes and a `CiResult`, for any
other commit it is `stale` and nothing is read. A comment by a person (not a system note) is a step note `in_review`; an approval
too, and "changes requested" on Bitbucket is a `changes_requested` note. A rework round from a review stays GitHub-only: these hosts do not
say whether the reviewer is trusted, so a review there never starts one.

**Polling.** A host whose webhook is configured is polled only as the safety net (`SDLC_GITHUB_POLL_SAFETY_SECONDS`); hosts without
one keep the normal interval (`SDLC_GITHUB_POLL_SECONDS`).

## Sandbox

The workspace plane runs code nobody here wrote: a repository's build scripts, its dependencies' install scripts and its tests, all
of which a pull request or a poisoned package can influence. The rules: test code never runs next to a credential, the test
runner has no network, and only the agent workspace reaches GitHub and only the install step reaches package mirrors.

**One process touches Docker: `sandboxd`** (`aegis-sdlc sandboxd`). It owns the Docker socket and exposes a narrow HTTP API behind
a bearer token (`SDLC_SANDBOX_TOKEN`, compared in constant time). Every container spec is a constant in
`aegis_sdlc/sandbox/specs.py`: callers choose an image *key* from an allow-list and pass argv, never mounts, privileges, networks,
users or arbitrary images. sandboxd keeps no state; each resource is named and labelled from the workspace id
(`sdlc.managed=true`, `sdlc.workspace`, `sdlc.kind`, `sdlc.run`), so the Docker daemon is the state.

| Kind | Purpose | Network | Credentials | Writable |
|---|---|---|---|---|
| `ws` (workspace) | holds the clone; runs the stdlib-only `aegis-ws` tool CLI; git clone and push | `sdlc-sb-ws` (internal) then the `ws` egress proxy: GitHub only | a GitHub token only in the environment of the single clone or push exec, never stored | the workspace volume |
| `deps` | runs install commands (`pip install`, `npm ci`, `mvn dependency:go-offline`, `go mod download`) on a snapshot | `sdlc-sb-deps` (internal) then the `deps` egress proxy: package mirrors only | none | the snapshot volume and the dependency cache |
| `run` (test runner) | runs the build and tests on the snapshot | none (`network_mode: none`) | none | the snapshot volume; the dependency cache is read-only |

All kinds run as `10001:10001` with `cap_drop: ALL`, `no-new-privileges`, no privileged mode, `init`, a private IPC namespace,
512 pids, 3 GB of memory (no swap), 2 CPUs, a read-only root filesystem and a 512 MB `/tmp` tmpfs. Storage is named volumes
only (no bind mounts), so it behaves the same on Linux and Docker Desktop. Install scripts are repository-controlled code, so
they never run in `ws`, which sees GitHub and, later, a push token.

A test run copies one side (`base` or `work`) of the workspace into a fresh snapshot volume (without `.git` and the top-level
`.sdlc`), runs `deps` then `run` against that copy, collects the result files, and deletes the snapshot. Tests can never modify
the workspace the agents read. Each side has its own dependency cache volume (`sdlc-deps-base-<id>`, `sdlc-deps-work-<id>`),
kept until the workspace is deleted: an install for the changed code cannot alter what the baseline run of the untouched code
sees, so a regression cannot be passed off as a failure that was already there.

Both sandbox networks are Docker `internal: true` networks (no route out). Each has its own Squid proxy attached to it and to an
outbound network; the proxy's only rule is a domain allow-list (`images/egress/allow-ws.txt`, `allow-deps.txt`) for `CONNECT
:443`; plain HTTP is refused, so no package arrives without TLS. Containers get `HTTP(S)_PROXY`; anything that ignores the proxy has
no route at all. sandboxd creates a missing network as internal and refuses to start if one exists with a route out.

Settings (sandboxd side, `SDLC_` prefix; sandboxd needs no database, Redis or signing key):

| Variable | Default | Meaning |
|---|---|---|
| `SDLC_APP_ENV` | required | `local`, `test` or `production` |
| `SDLC_SANDBOX_TOKEN` | required | bearer token, at least 16 characters; the worker uses the same variable |
| `SDLC_SANDBOX_IMAGES` | required | JSON map of image key to pinned reference (a tag other than `latest`, or a digest); must include `workspace`; add `browser` (built from `images/browser`) for screenshots (see Tester) |
| `SDLC_SANDBOX_WS_NETWORK` / `SDLC_SANDBOX_DEPS_NETWORK` | `sdlc-sb-ws` / `sdlc-sb-deps` | the two internal networks (must differ) |
| `SDLC_SANDBOX_WS_PROXY` / `SDLC_SANDBOX_DEPS_PROXY` | `http://sdlc-egress-ws:3128` / `http://sdlc-egress-deps:3128` | the egress proxies' URLs on those networks |
| `SDLC_SANDBOX_ALLOW_FIXTURES` | `false` | allow `fixture` sources (tests only); sandboxd refuses to start with it `true` in production |
| `SDLC_SANDBOX_MAX_WORKSPACES` | `10` | workspaces at once; more is `409 too_many_workspaces` |
| `SDLC_SANDBOX_RUN_TIMEOUT_MAX` | `3600` | longest `timeout_s` a run may ask for |
| `SDLC_SANDBOX_URL` | unset | where the worker reaches sandboxd (worker side, with `SDLC_SANDBOX_TOKEN`) |

API (envelope as in the main API; every `/v1` route needs `Authorization: Bearer <token>`, `/healthz` does not):
`POST /v1/workspaces`, `GET /v1/workspaces`, `DELETE /v1/workspaces/{id}`, `POST /v1/workspaces/{id}/exec` (runs `aegis-ws <tool>
<args>` as argv, never a shell; `tool` must be in `WS_TOOLS`), `POST /v1/workspaces/{id}/fetch` (GitHub HTTPS clone with an
optional token, or a test fixture), `POST /v1/workspaces/{id}/runs` (202, runs in a background thread), `GET /v1/runs/{id}` (held
in memory for an hour). The worker uses `aegis_sdlc.sandbox.client.HttpSandboxClient`; code that needs a sandbox takes a
`SandboxClient` and tests use `tests/fakes/sandbox.py`.

Residual risks:

- A dependency install script can still send the source code to an allowed package registry. Use an internal read-only mirror in
  production to close it.
- The Docker socket still grants root to anyone who compromises sandboxd itself. Keep sandboxd small, run it alone, and never
  expose it beyond the control network.
- Containers on one sandbox network can reach each other (a proxy has to be reachable, so inter-container traffic cannot be
  switched off). Nothing listens in `ws`, `deps` or `run`, but a process in one `deps` container can probe another workspace's.
- Volumes have no size quota on the default `local` driver; a run that fills its snapshot volume fills the Docker host's disk until
  the run ends. Run limits (`timeout_s`) bound how long that lasts.

Run the `docker`-marked tests (they need the Docker socket and the internet) from the repository root:

```
docker compose -f docker-compose.sandbox-test.yml run --rm sandbox-test
docker compose -f docker-compose.sandbox-test.yml down -v
```

The compose file starts sandboxd, both proxies and the networks, builds the workspace and egress images, and mounts
`/var/run/docker.sock` into sandboxd and the test container (it is root on the host: development and CI only). The default
`docker-compose.test.yml` run never gets the socket and skips these tests (`-m "not docker"`).

## Tester

The tester stage (`agents/dev_qa/stage.py`) runs the repository's tests on the work tree and on base and reports `passed`,
`tests_failed` or `cannot_run`. It is registered when `SDLC_SANDBOX_URL` is set; otherwise the stage stays `stage_not_built`.

**How the build is found** (`workspace/detect.py`, first match wins; the files are read through `WorkspaceRepoFiles`, so the same
hidden-path and redaction rules apply as for agents):

1. the repository's **override** (`aegis-sdlc repo set-build`),
2. **GitHub Actions** (`.github/workflows/*.yml`): the first job with a test command; only known install and test forms are taken
   (`pip install`, `npm ci`, `mvn ... test`, `go test`, ...), anything with a secret, a shell metacharacter or a custom script is
   skipped, never executed,
3. **files at the root**: `pyproject.toml`/`setup.py`/`requirements*.txt` (Python), `package.json` with a `test` script (Node;
   JUnit only when `jest-junit` or vitest is already a dependency, else the exit status), `pom.xml` (Maven),
   `build.gradle(.kts)` (Gradle), `go.mod` (Go). Nothing found, or several stacks side by side, is a `cannot_run` question.

Image keys: `python-3.11|3.12|3.13`, `node-20|22`, `maven-3.9-jdk-17|21`, `gradle-8-jdk-17|21`, `go-1.22|1.23` (the nearest
supported version is chosen). Set an override when detection is wrong or the question came back:

```
aegis-sdlc repo set-build aegis acme shop --image python-3.12 --install "pip install -r requirements.txt && pip install pytest"   --test "python -m pytest -q --junitxml=/src/.sdlc-results/junit.xml" --format junit
aegis-sdlc repo set-build aegis acme shop --clear      # detect again
```

`--format` is `junit` (reports under `/src`, picked up by the default globs of the stack), `go-json` or `exit-code` (the default:
red or green only).

**What the sandbox changes in a plan** (`workspace/runplan.py`, the one place a `BuildPlan` becomes a sandbox request): the
container root is read-only and `/tmp` is `noexec`, so Python installs with `pip install --target /deps/site` (editable installs
become plain ones, a pip self-upgrade is dropped) and runs with `PYTHONPATH=/deps/site:/src` and `python -m pytest`; Go builds
its test binaries under `/src/.sdlc-results` (`GOTMPDIR`); Maven gets a `settings.xml` with the deps proxy for the install step
(the JVM ignores `HTTPS_PROXY`), a best-effort test run there to fetch the surefire provider for the offline test step, and
`-Djansi.tmpdir`. Node needs nothing.

**The verdict** (`workspace/compare.py`): base is always run, once per work item, base commit and plan (a finished `base` row in
`test_runs` is the cache). Work must have no failing test that passes on base, and the reproduction tests of QA's latest
`test_written` outcome must pass. The behavioural check catches what static rules cannot: every test that passed on base must
be reported as passed on work (skipped, xfailed, errored or missing is `tests_failed`, summary starting `tests_weakened:` and
naming the ids), and a work run that reports fewer tests than base fails even with exit status 0. A build the Coder broke
(install, collection, timeout, no results) is `tests_failed`; the same breakage on base, or an `exit-code` repository that is red
on both sides, is a `cannot_run` question. Each run is stored in `test_runs` (plan, exit codes, counts, failing ids, redacted
output tail, every parsed result for the cache); `work_items.build_plan` holds the last plan.

| Variable | Default | Meaning |
|---|---|---|
| `SDLC_TEST_RUN_TIMEOUT_SECONDS` | `900` | limit for each of the install and the test step of one run (sandboxd caps it at `SDLC_SANDBOX_RUN_TIMEOUT_MAX`) |

A run that is still going at `SDLC_STAGE_TIMEOUT_SECONDS` becomes an `error` outcome (sandboxd is not told to stop it; it ends at
its own timeout).

The end-to-end tests (`tests/sandbox/live/test_tester_live.py`, one per sample repo under `images/workspace/fixtures`) need
PostgreSQL as well as the sandbox, which `docker-compose.sandbox-test.yml` provides. The first Maven and Node runs download their
dependencies and take minutes; run one repo with `pytest -m docker --no-cov -k go_tiny tests/sandbox/live`.

### Screenshots

When a repository has a **preview profile** and the tester passes a change, it also screenshots the app built from base and
from the change, so a reviewer sees the page before and after without deploying anything (`workspace/preview.py`). For each
side it starts one more sandbox run with the profile's image: the install step (package mirrors only), then the app started in
the background and `sdlc-screenshot` (headless Chromium) opening each page, in the same container with no network. The browser
reaches only the app on loopback; every other request is aborted. The run leaves a PNG per page (the 1280x800 viewport) and a
manifest; sandboxd returns PNG result files base64-encoded.

```
aegis-sdlc repo set-preview aegis acme shop --install "npm ci" --start "npm run preview -- --port 4173" \
  --url http://127.0.0.1:4173 --path / --path /orders          # --image defaults to browser
aegis-sdlc repo set-preview aegis acme shop --clear
```

- **Image.** `images/browser` (Node and npm for the app, Playwright and Chromium for the tool). Build it and map it in
  `SDLC_SANDBOX_IMAGES`, for example `"browser": "sdlc-browser:local"`. An app on another runtime needs an image with that
  runtime and the tool.
- **Limits.** One to five pages; the URL is `http://127.0.0.1:<port>` or `http://localhost:<port>`; each page has 30 s, the app
  120 s to answer, and a PNG at most 2 MiB.
- **Never a verdict.** Screenshots are evidence for people. An app that does not start, a page that fails, an unknown image or
  the stage deadline is written on the screenshot rows (`error`); the tester's outcome stays as it was. A failing change gets no
  screenshots.
- **Reading them.** `GET /v1/work-items/{id}/screenshots` lists one entry per page and side (path, HTTP status, title, `error`,
  `has_image`); `GET /v1/work-items/{id}/screenshots/{screenshot_id}` returns the PNG. Both are in the contract and go through
  the Public API gateway like the other work-item reads.
- **Not yet.** Pre QA and Post QA do not screenshot the deployed app: that needs a way out of the sandbox to the app's host,
  which today's egress design does not have.

## Edit policy

Agents change a work item's workspace only through `WorkspaceTools` (`workspace/tools.py`); every rule is a pure function in
`workspace/policy.py` and runs on the worker. The container CLI (`aegis-ws`) holds none of it: it reads and writes files, never
follows a link, and applies a whole edit set or none of it.

Three kinds of path: **hidden** (secrets; they stay in the tree for builds and tests but no tool lists, reads, searches, diffs or
edits them, and a path is hidden when *any* component matches), **protected** (readable, never editable: CI definitions, ownership,
git internals, the repository's own gitignore-style list) and everything else.

**Test integrity has three layers.** Static checks cannot close test weakening (a new `conftest.py` hook, `expectedFailure`,
`test.failing`, a `TestMain` that never calls `m.Run()`, `pytest || true` in a Makefile, ...), so the barrier is elsewhere:

1. **Edit scopes** (`propose(edits, summary, *, scope="coder" | "qa")`), checked on every edit before any other rule:
   - the **Coder** (the default) may not create, replace or delete a test file or test infrastructure (`is_test_path`,
     `is_test_infrastructure`: pytest/tox/jest/vitest/maven/gradle/go/make/docker configuration, lock files, test resources,
     `conftest.py`, ...). It gets `out_of_scope`: fix the code, and ask the approver (`needs_info`) for dependency or build changes;
   - **QA** may only *create* files named like a new test (`test_*.py`, `*_test.py`, `*Test.java`, `*Tests.java`, `*IT.java`,
     `*.test.ts`, `*.spec.ts`, `*_test.go`) in a directory that already exists in base; never replace, delete or create
     infrastructure. A new QA file may not hold a pytest hook, `pytest_plugins`, `__test__`, a non-empty `setUpModule`, a Go
     `TestMain`/`init()`/`//go:build`, Java `@ExtendWith`/`@TestInstance`/an exiting static block, or `jest.retryTimes`,
     `test.failing` or a `beforeAll`/`afterAll` that touches `process`; the skip and secret checks apply as well.
2. **Behavioural check in the tester** (story 07b): base and work are both run; a test that passed on base must still run and pass
   on work, and fewer results than base fail the run. This catches what no static rule sees.
3. **The Reviewer** (Phase 5) reads every diff.

The static test-weakening checks (removed tests, skips, fewer assertions, early exits, deselecting configuration) stay as an early
warning for QA files and direct calls; they are no longer the barrier.

**Secrets.** Redaction runs on the whole file before an agent sees a slice, hides whole private-key blocks and values on the lines
below a credential-looking name (YAML block scalars, INI continuations), and keeps line numbers. Redaction is also a guard on what
the agent can learn: `grep` is matched against the redacted line (never the hidden value), a `replace` matches the redacted view and
cannot cover a hidden value, and a proposal that would show a value hidden in a file it touches (renaming `db_password`) is refused
(`secret_exposed`). `diff()` never lists hidden files, and every check normalises CRLF and bare CR first.

Residual risks:

- Secrets embedded in ordinary source code (a key inside a string with no credential-like name, a value split in ways the joined view
  does not rebuild) cannot be fully protected by redaction. The gateway's own redaction and on-prem models are the backstop.
- Hidden values shorter than six characters are not tracked, so they can be shown again by a rename.
- Code that is not one of the five languages is only covered by the token and name patterns.
- The static weakening checks are patterns: only layers 1 to 3 together stop a determined attempt.
- `grep` patterns run on the worker; the classic runaway shape `(a+)+` is refused, other pathological patterns are bounded only by
  the 500 character cap.

## Live console (local testing only)

A small JSON API plus a Streamlit screen to watch the agents work (each step, the reasoning, tool calls) and act as the operator
(cancel, answer, request changes, environment resolved, revert, global stop; in the harness also start a demo incident and merge its PR).
**It has no sign-in. Never enable it on a server.** It is off unless `SDLC_CONSOLE_ENABLED=true` and binds to loopback by default.

In the harness: `e2e/run.sh`, which starts the `console` service on http://127.0.0.1:8095 (API only), then the screen:

    pip install -r console/requirements.txt
    streamlit run console/streamlit_app.py        # SDLC_CONSOLE_API overrides the API address

Standalone (with the usual `SDLC_*` settings): `SDLC_CONSOLE_ENABLED=true aegis-sdlc console --host 127.0.0.1 --port 8095`.
The demo buttons need `SDLC_CONSOLE_DEMO_AEGIS_URL` and `SDLC_CONSOLE_DEMO_GITHUB_URL` (the harness sets them; owner and repo
default to `acme` / `shop-totals`, see `SDLC_CONSOLE_DEMO_OWNER` and `SDLC_CONSOLE_DEMO_REPO`).

To remove it: delete `src/aegis_sdlc/console/`, `tests/console/`, `console/`, the `console` command in `cli.py`, the `console_*`
settings in `config.py`, and the `console` service (and `PORT_CONSOLE`) in `e2e/docker-compose.yml` and `e2e/.env.e2e`.

## Run the checks (Docker only)

No local Python, uv or make is needed. From the repository root:

```
docker compose -f docker-compose.test.yml run --rm test
docker compose -f docker-compose.test.yml down -v
```

The first command builds the `dev` image, starts PostgreSQL 16 and Redis 7, then runs `ruff check`, `ruff format --check`,
`mypy --strict src tests` and `pytest --cov` (unit and integration tests; the `docker`-marked sandbox tests are skipped, see Sandbox). The second removes the containers and volumes.

With make (Linux, CI), from the repository root: `make test-docker`, `make lint-docker`, `make lock-docker` (refresh `uv.lock`). With
Python 3.12 and uv: `make install`, `make lint`, `make typecheck`, `make test`.

## Commands

`aegis-sdlc serve | sandboxd | migrate | worker | beat | generate-signing-key --out PATH | verify-step-log | stop | resume | tokens`
(and `item checkpoints`, `lessons list | delete`: see "The AI Supervisor and the Dev team"; `events parked | replay`: see
"Logs and metrics")

Set up a client before it can send work (`SDLC_*` settings must be in the environment):

```
aegis-sdlc client add aegis Aegis https://aegis/hooks/sdlc https://aegis/.well-known/jwks.json
aegis-sdlc repo add aegis acme shop main
aegis-sdlc client list | stop aegis --reason ... | resume aegis
aegis-sdlc stop --reason "incident" --by alice | resume --by alice
aegis-sdlc repo list [--client aegis] | disallow aegis acme shop
aegis-sdlc repo set-source aegis acme shop https://github.com/acme/shop
aegis-sdlc repo set-build aegis acme shop --image python-3.12 --test "python -m pytest" --format exit-code   # see Tester
aegis-sdlc repo set-app aegis acme shop --url https://shop.acme.example --version-url https://shop.acme.example/version --auth-env ACME_APP_AUTH   # see below
aegis-sdlc repo set-app aegis acme shop --url https://staging.acme.example --environment staging   # one profile per environment
aegis-sdlc repo github-check acme shop --base-branch main   # the same checks as POST /v1/repositories/check
aegis-sdlc repo set-preview aegis acme shop --start "npm run preview -- --port 4173" --url http://127.0.0.1:4173 --path /   # see Tester, Screenshots
```

`repo set-app` sets the deployed app that Pre QA and Post QA test, and replaces the whole profile (omitted options are cleared). The
`app_request` tool reaches only the scheme and host of `--url`; it sends GET and HEAD only unless `--allow-writes` is given (an
operator's grant: a client cannot set it over the API). With `--auth-env` it sends the `Authorization` header value held in that
environment variable of the worker. Without a profile the Deployment checker fails the item with `deploy_not_confirmed` (`detail`
`no_app_profile`).

**Which app addresses are reached** (`integrations/app_address.py`, against server-side request forgery). Never: loopback,
link-local, unspecified, multicast and reserved addresses, and cloud metadata and platform addresses (`169.254.169.254`,
`fd00:ec2::254`, `100.100.100.200`, `168.63.129.16`, ...). Private addresses (10/8, 172.16/12, 192.168/16, 100.64/10, fc00::/7)
only inside the networks listed in `SDLC_APP_NETWORKS` (comma-separated CIDRs, for an app on the service's private network).
Public addresses always. The URL is checked when it is set (CLI and API; a name that does not resolve yet is accepted) and again
at every request: the app's HTTP client resolves the host itself, checks every address and connects to a checked one, so a name
that later points inside is refused (TLS still verifies the name's certificate).

### Environments

**App down.** Pre QA probes the app of the item's environment first (the version URL, `/`, `/health`, `/healthz`: any answer below
500 is up). Unreachable, timeouts or 5xx everywhere put it in app-down mode (`agents/pre_qa/app_down.py`), which never ends as
`NOT_REPRODUCIBLE`. It finds the deployed commit (the version URL, else the last `Deployed` commit recorded for that repository and
environment, else the base branch head), fetches it into the workspace, starts it in the sandbox with the repository's **preview
profile** (`repo set-preview`: `--image`, `--install`, `--start`, `--url`, and the first `--path` is its health page) and puts the
workspace back on the base branch. The same error class or stack-frame file as Aegis's evidence is a code issue (the startup failure
is the reproduction; acceptance criteria are "the app starts and answers its health check" and the incident's check); a clean start
is an `ENVIRONMENT_ISSUE` with the likely causes read from the log lines; a run that cannot settle it (no preview profile, install
failure, a database or secret the sandbox lacks, a different crash, a refused image) goes to a code-level pass in which the model maps
the evidence onto the code or asks a person (`NEEDS_INFO`). The result carries `reproduced_on` (`deployed`, `sandbox (app down)`,
`code (app down, not runnable)`); it is in `summary.pre_qa` and in the `environment_issue` event (with `app_down`). The deployment
checker waits for the app to answer again ("the deployed app is not answering yet") and Post QA is not verified while it is down.

A repository can have an app profile per **environment** (`repository_apps`, migration 0014). `repo set-app` without `--environment`
sets the **default** profile (the `app_*` columns of the repository); with `--environment staging` it sets that environment's.
A work item may name `"environment": "staging"`: Pre QA, Post QA and the Deployment checker then use that environment's profile,
and the default profile when the repository has none for it (or the item names no environment). The environment of an item is
stored in `work_items.environment`.

## Registering repositories over the API

A client registers its own repositories with signed calls, like work items (`aegis-sdlc repo ...` stays for operators). The
public contract is `contracts/sdlc-service.v1.yaml`; through the Public API gateway they are the same routes.

| Call | What it does |
|---|---|
| `POST /v1/repositories/register` | Idempotent upsert of `repo add` + `repo set-source` + the app profile of one environment. Body: `host`, `owner`, `name`, `host_url`, `base_branch`, `environment`, `app` (`url`, `version_url`, `allow_writes`). Answers `{registered, repository_id, checks}`. |
| `POST /v1/repositories/check` | Plain-language checks, registering nothing: `access` (GitHub: the App is installed and can make a one-repository token; other hosts: the token sees the repository), `base_branch`, `base_protected`, `ci_visible`. Answers `{ok, checks: [{name, ok, detail}]}`. |
| `POST /v1/repositories/remove` | With `environment`: drops that app profile. Without: stops allowing the repository (`repo disallow`). |

The source URL is derived from the host (`github.com/<owner>/<name>`, the `host_url` or `gitlab.com` for GitLab, `bitbucket.org`,
`dev.azure.com/<org>/<project>/_git/<name>`), and every rule of the CLI applies (`aegis_sdlc.services.repo_registry` is shared by
both). `app.url` null removes the environment's profile. The checks in `register`'s answer are `check`'s, by name; a failed one does
not undo the registration. `app.allow_writes` true is refused (422): writes to the app are an operator's grant
(`repo set-app --allow-writes`), which a registration keeps while the app's scheme and host stay the same and drops when they
change. `host_url` must be an allowed code host (`SDLC_CODE_HOST_URLS`) and `app.url` an allowed app address (see Commands).

## Settings

Environment variables with the `SDLC_` prefix. Settings without a default must be set; the service refuses to start otherwise.

| Variable | Default | Meaning |
|---|---|---|
| `SDLC_DATABASE_URL` | required | `postgresql+asyncpg://...` URL of database `aegis_sdlc` |
| `SDLC_REDIS_URL` | required | Redis URL, the Celery broker and result backend |
| `SDLC_SIGNING_KEY_FILE` | required | Ed25519 private key (PKCS#8 PEM); refused when `SDLC_APP_ENV=production` |
| `SDLC_APP_ENV` | required | `local`, `test` or `production` |
| `SDLC_AEGIS_BASE_URL` | required | Aegis base URL for the approval check; `https` when `SDLC_APP_ENV=production` |
| `SDLC_SIGNING_KEY_ID` | `sdlc-1` | `kid` in our tokens and in `/.well-known/jwks.json` |
| `SDLC_SERVICE_ID` | `aegis-sdlc` | `iss` on what we sign and the `aud` we require |
| `SDLC_TOKEN_MAX_LIFETIME_SECONDS` | `60` | longest `exp - iat` accepted |
| `SDLC_CLOCK_SKEW_SECONDS` | `30` | clock difference tolerated when checking `iat` and `exp` |
| `SDLC_JWKS_CACHE_SECONDS` | `300` | how long a client's key set is reused |
| `SDLC_DAILY_WORK_ITEM_LIMIT_PER_CLIENT` | `20` | work items accepted per day from one client |
| `SDLC_DAILY_WORK_ITEM_LIMIT` | `20` | work items accepted per day from all clients together |
| `SDLC_OPEN_PRS_PER_REPO_LIMIT` | `5` | open pull requests per repository |
| `SDLC_CONCURRENT_WORK_ITEMS` | `2` | work items processed at once |
| `SDLC_MAX_ROUNDS` | `3` | rework rounds per work item (1 to 3) |
| `SDLC_STAGE_TIMEOUT_SECONDS` | `1800` | longest a stage runner may take before the run counts as an error |
| `SDLC_TEST_RUN_TIMEOUT_SECONDS` | `900` | limit for each of the install and the test step of one sandbox run (see Tester) |
| `SDLC_NEEDS_INFO_REMIND_HOURS` | `24` | an unanswered question is sent again this often (must be less than the timeout) |
| `SDLC_NEEDS_INFO_TIMEOUT_HOURS` | `72` | an item whose question stays unanswered this long fails with `no_answer` |
| `SDLC_CI_TIMEOUT_HOURS` | `6` | a published pull request with no CI result this long fails with `ci_timeout` |
| `SDLC_DEPLOY_TIMEOUT_SECONDS` | `3600` | how long after its first check the Deployment checker waits for the app to show the merged commit, then fails with `deploy_not_confirmed` |
| `SDLC_DEPLOY_POLL_SECONDS` | `60` | pause between two checks of the Deployment checker |
| `SDLC_LLM_TIMEOUT_SECONDS` / `SDLC_LLM_MAX_RETRIES` | `120` / `2` | per-call limit and 5xx retries of the Aegis gateway client (see `agents/README.md`) |
| `SDLC_CODE_HOST_URLS` | unset | self-managed GitLab or Azure DevOps hosts repositories may name (`https://<host>[:port]`, comma-separated); gitlab.com and dev.azure.com are always allowed |
| `SDLC_APP_NETWORKS` | unset | private networks a deployed app may be on (CIDRs, comma-separated); loopback, link-local and cloud metadata are never reached |
| `SDLC_GITLAB_WEBHOOK_SECRET` | unset | enables `POST /v1/webhooks/gitlab`; the webhook's secret token, at least 16 characters |
| `SDLC_BITBUCKET_WEBHOOK_SECRET` | unset | enables `POST /v1/webhooks/bitbucket`; the webhook secret, at least 16 characters |
| `SDLC_AZURE_WEBHOOK_USER` / `SDLC_AZURE_WEBHOOK_PASSWORD` | unset | enable `POST /v1/webhooks/azure`; set both, the password at least 16 characters |
| `SDLC_ORCHESTRATOR` | `graph` | `graph` (the AI Supervisor) or `pipeline` (the v5 flow, the off switch) |
| `SDLC_SUPERVISOR_AGENT_KEY` / `SDLC_DEV_LEAD_AGENT_KEY` | `sdlc_supervisor` / `sdlc_dev_lead` | Aegis agent keys the deciders call the gateway as |
| `SDLC_REQUIRED_BEFORE_PR` | `dev_qa,security_scan,reviewer` | checks the latest change must pass before its pull request is opened |
| `SDLC_MAX_ITEM_TOKENS` | `2000000` | model tokens one work item may use (deciders and agents together) |
| `SDLC_MAX_CODER_RUNS_PER_ROUND`, `SDLC_MAX_DECISIONS_PER_ITEM`, `SDLC_MAX_AGENT_REPEATS`, `SDLC_STALLED_DAYS` | `3`, `100`, `3`, `7` | the graph's other hard limits |
| `SDLC_DECIDER_GIVE_UP_HOURS` | `24` | a work item with no valid decision this long fails |
| `SDLC_GRAPH_LOCK_TIMEOUT_SECONDS` | `120` | how long a task waits for a work item's graph lock before handing its run back |
| `SDLC_CHECKPOINT_RETENTION_DAYS` | `30` | days LangGraph checkpoints are kept after an item ended |
| `SDLC_LOG_LEVEL` / `SDLC_LOG_FORMAT` | `INFO` / `json` | log level, and `json` lines or `text` |
| `SDLC_AGENT_MAX_STEPS` / `_MAX_SECONDS` / `_MAX_TOKENS` | `40` / `1200` / `400000` | budgets of one agent loop run (the wall clock is held under the stage timeout) |
| `SDLC_AGENT_TOOL_TIMEOUT_SECONDS`, `_OBSERVATION_CHARS`, `_HISTORY_CHARS`, `_CONTEXT_CHARS`, `_RECENT_STEPS`, `_WINDOW_LINES`, `_MAX_FORMAT_ERRORS`, `_MAX_REFUSALS` | `120`, `6000`, `40000`, `40000`, `6`, `100`, `5`, `10` | loop tool limit, observation/history/context sizes, steps kept in full, view window, consecutive-failure caps |

## Endpoints

| Path | Answer |
|---|---|
| `GET /healthz` | 200, liveness, in the response envelope |
| `GET /readyz` | 200 when the database answers, else 503, in the response envelope |
| `GET /metrics` | Prometheus gauges for the operators' scraper (see Logs and metrics); not forwarded by the gateway |
| `POST /v1/github/webhook`, `POST /v1/webhooks/{gitlab,bitbucket,azure}` | code host webhooks (see the host sections); 404 until the host's secret is set, 401 on a bad secret |
| `GET /.well-known/jwks.json` | our public key set, plain JWKS (not enveloped) |
| `POST /v1/work-items` | signed, needs `Idempotency-Key`; 202 new, 200 repeat, 409 same key other body |
| `GET /v1/work-items/{id}`, `GET /v1/work-items/{id}/events` | the caller's own item and its events |
| `POST /v1/work-items/{id}/answers` | answer the open question; 202, 409 `no_open_question` / `question_mismatch` |
| `POST /v1/work-items/{id}/cancel` | 202, 200 if already cancelled, 409 `already_finished` |
| `POST /v1/work-items/{id}/changes-requested` | only for a `DONE` item; 202, 409 `not_done`, 409 `repository_not_allowed` (the repository was removed since) |
| `POST /v1/work-items/{id}/environment-resolved` | a person confirms the environment is fixed; only for an `ENVIRONMENT_ISSUE` item; 202, 409 `not_environment_issue` |
| `POST /v1/work-items/{id}/revert` | `{by, reason}`: opens a revert pull request for the merged fix (GitHub `revertPullRequest`, GitLab revert API, Azure DevOps revert API; Bitbucket has none: 422 `revert_not_supported`). Only for `MERGED`, `DEPLOYING`, `POST_QA`, `RESOLVED`, or `FAILED` after a merge; the status does not change, `summary.revert` and a `revert_opened` event carry the pull request, and a person merges it on the host. 202, 409 `not_merged` / `revert_already_opened` / `repository_not_allowed`, 422 `revert_not_supported` / `revert_branch_exists` / `provider_not_configured`, 502 `code_host_error` |
| `GET /v1/work-items/{id}/steps?after=&limit=` | the item's step-log entries, oldest first |
| `GET /v1/work-items/{id}/questions` | every question asked, with its answer |
| `GET /v1/events?after=&limit=` | the caller's event stream, oldest first |
| `GET /v1/incidents/{incident_key}/audit-ledger?cursor=&limit=` | the audit ledger of the caller's incident, oldest first, paged (`cursor` is a step id) |
| `GET /v1/incidents/{incident_key}/sub-ledger` | the consolidated record of the incident, rebuilt from the audit ledger and work items after each decision |
| `POST /v1/incidents/{incident_key}/closure` | close or reopen the incident (`status` `closed` or `reopened`, with `by` and `note`); appends an audit entry |

The `/v1` endpoints need `Authorization: Bearer <JWS>`; see the contract for the token claims. Run a worker and `beat` for intake,
stages, the tick (every 60 s), event delivery (swept every 30 s) and the hourly purge of expired request nonces.

**Knowledge base (Aegis must provide it).** Pre QA searches Aegis's knowledge base of past incidents and known environment problems
with `POST /api/v1/sdlc/knowledge-base/search` on `SDLC_AEGIS_BASE_URL`, signed like the work-context call. The request body has
`query` and `top_k`; the answer is `{results: [{id, title, summary, cause, fix, pr_url?, score}]}`, bare or in the `{success, data}`
envelope. If the search fails, Pre QA carries on without it.
