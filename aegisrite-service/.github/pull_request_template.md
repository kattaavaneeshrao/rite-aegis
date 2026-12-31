## Summary

**Target branch:** <!-- dev / sit / main -->
**Type of change:** ☐ Feature ☐ Bug fix ☐ Enhancement ☐ Hotfix ☐ Config / deploy only ☐ Refactor ☐ Docs

<!-- 2–4 lines: what changed and why, in plain words. -->

### Jira
| Type (Story / Task / Bug) | Key | Sprint | Summary |
|---|---|---|---|
| | | | |

### For a bug
<!-- Delete this section for anything else. -->
- **Seen:**
- **Expected:**
- **Steps to reproduce:**
- **Who or what is affected:**

## What this touches
<!-- Tick every area the change touches; CI runs each area's tests when its files change. -->
- [ ] Backend API / agents / workflows (`backend/app`)
- [ ] Database migration (`backend/alembic/versions`)
- [ ] Signals, Kafka topics or detection rules
- [ ] Knowledge base (`services/kb`) or packs (`packs/`)
- [ ] Decision gate policies (`policies/aegis`)
- [ ] Sign-in service or connectors
- [ ] Prompts (`backend/app/prompts`)
- [ ] Settings (`.env.example`)
- [ ] Deployment: Helm chart, workflow or images (`.github/`, Dockerfiles, `docker/`)
- [ ] Docs only

## Deploying it
- **New or changed settings:** <!-- names, or "None". Each one must be added to the GitHub Environments dev and sit before the deploy (.github/deploy/SETTINGS.md), or the deploy stops and lists it. -->
- **Migration:** <!-- "None", or what it does. Is the downgrade safe? Does it lock or rewrite a large table? -->
- **Manual steps after the deploy:** <!-- e.g. an Admin imports a pack, edits a System Map; or "None" -->
- **Depends on:** <!-- another PR, the aegisrite-web console, the SDLC service; or "None" -->
- **Rollback:** <!-- "Re-run the previous deploy" is enough unless a migration or a setting makes it otherwise -->

## How it was tested
<!-- Tick what you ran. Put commands and their output, screenshots or API calls under "Evidence". -->
- [ ] `ruff check` and `mypy` pass for the code I changed
- [ ] `pytest` passes; new behaviour has tests
- [ ] `opa test policies`; a policy change bumps `policies/aegis/meta.rego`'s version
- [ ] `alembic upgrade head` and `downgrade` render (`--sql`)
- [ ] Helm chart: `helm lint` / `helm template` (for deployment changes)
- [ ] Tried in a running stack (local Docker or the dev environment)

**Evidence:**
| Scenario | Expected | Actual |
|---|---|---|
| | | |

## Self-review
- [ ] No secrets, keys or real customer data in code, tests, logs or prompts
- [ ] Settings come from `.env` / the database, with no hard-coded hosts, URLs or fallbacks
- [ ] Model prompts are in `backend/app/prompts`, not strings in code
- [ ] Logs and API responses don't expose personal data or secrets (redaction applies)
- [ ] Access checks enforced for every new endpoint (roles / step-up)
- [ ] Docs updated where behaviour or setup changed
- [ ] Branch is up to date with the target branch

**Known issues / risks:** <!-- or "None" -->

---

### Reviewer
- [ ] Deploy, settings and rollback notes are clear
- **Decision:** ☐ Approved ☐ Changes requested
- **Comments:**
