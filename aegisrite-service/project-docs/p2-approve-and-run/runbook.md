# Phase 2 Runbook: Approve and Run

For whoever is on call for Aegis. Phase 2 is the first phase in which Aegis changes something in a product. So every failure here ends in one of two places: nothing is called, or a person looks at it. The [Phase 1 runbook](../p1-shadow-healing/runbook.md) still covers the worker, Core, OPA and packs.

Commands assume LOCAL_STACK from the repository root. `docker compose …` below is short for `docker compose --env-file .env -f docker/docker-compose.yml …`.

| Symptom | Section |
|---|---|
| Stop everything now | [Kill switch](#kill-switch) |
| An incident stays Executing | [Action stuck Executing](#action-stuck-executing) |
| Actions fail with "product unreachable" | [Product endpoint down](#product-endpoint-down) |
| The kill switch went on while an action was running | [Kill switch during a call](#kill-switch-during-a-call) |
| Incidents say "Aegis has no key to sign the action with" | [Signing key missing](#signing-key-missing) |
| An approval stays pending | [Approval stuck pending](#approval-stuck-pending) |
| People are signed out, or asked to confirm it's them | [Sign-in and sessions](#sign-in-and-sessions) |
| Nobody can sign in; the API answers 503 `SESSIONS_UNAVAILABLE` | [Redis down](#redis-down) |

---

## Demo script (guide section 1)

One-time setup:
1. `make up PROFILE=mocks`. This starts the stack and the mock RiteSync endpoint. The first time, it also creates `.secrets/action-signing.pem`; an existing key is never replaced.
2. `make set-mode ENV=LOCAL_STACK MODE=supervised REASON="Phase 2 demo" BY=admin@aegis.local`.

Then, in the console at http://localhost:5173:
1. **Inject the fault.** Sign in as `admin@aegis.local`, Admin (only an Admin injects faults, since 18-Oct), choose LOCAL_STACK and press **Simulate F01 in LOCAL_STACK** on Incidents & Approvals. The incident shows **Awaiting approval**, and the header's **Approvals** count goes up.
2. **Try to approve your own fault.** Open the approval: the Admin who injected the fault can't decide it.
3. **Approve as someone else.** Sign out, then sign in as `oncall@aegis.local`, On-Call. Approve with a reason; a sign-in older than 15 minutes is asked to confirm first. Within seconds the incident goes **Executing**, then **Resolved**. The resolution record says *verified*.
4. **The kill switch at the last check.**
   - As the Operator, press **Simulate Rule F01** again. The first incident is resolved, so this raises a new one, which waits for approval.
   - Turn the kill switch on from the header, then approve as On-Call.
   - The action is refused at its last check, nothing reaches the mock, and the incident shows "Held: kill switch is on".
   - Sign in as an Admin and release the switch. The incident is re-evaluated and asks for approval again.
5. **Check the ledger.** Open **Audit Ledger** and verify the chain.

To show a replayed token being refused, run the mock's tests (`python -m pytest ../mocks/ritesync-actions -q` from `backend/`), or call the mock twice with one token.

---

## Kill switch

**When.** Something is going wrong in a product and you don't yet know why.

**Do.**
- **Console:** the header's **Stop all actions**, with a reason. Admins, Operators, On-Call and SecOps can do this. It takes effect at once: every action's last check reads the switch, just before the call.
- **Break glass, without the console:** `make killswitch ON=true REASON="…" BY=you@rite.digital`.

**What happens.** Detection carries on. New decisions hold (check 1), and incidents show "Held: kill switch is on". Calls already accepted by a product are not recalled; see [Kill switch during a call](#kill-switch-during-a-call).

**Releasing.** An Admin who signed in within the last 15 minutes uses **Release** in the header or on the Governance page. Held incidents are re-evaluated, highest priority first, and each asks for approval again.

## Action stuck Executing

**Signs.** An incident shows **Executing** for longer than its action's time limit (`ACTION_MAX_RUNTIME_SECONDS`, 10 minutes by default). Its Action panel shows the product's execution id.

**What happens meanwhile.** The action workflow polls the product every 5 seconds. At the time limit it marks the action failed and the incident **Failed**.

**Do.**
1. `docker compose logs --tail 200 worker | grep action:`. The workflow id is `action:<incident id>:<attempt>`.
2. With `make up PROFILE=tools`, open the Core UI and find that workflow. Its history shows the last poll.
3. Ask the product team about the execution id. Aegis can't recall an action it called.
4. Once it's Failed, a person decides what to do, then closes the incident with a reason. The resolution record needs categorising.

## Product endpoint down

**Signs.** Approvals show "Couldn't be checked: The product could not be reached". Actions end **Failed** with reason `product_unreachable`.

**What happens meanwhile.** The executor retries each call five times with the same Idempotency-Key, then fails the action for people.

**Do.**
1. Check the address for the environment in `ACTION_ENDPOINTS` in `.env`. An environment without one can't run actions at all.
2. In LOCAL_STACK, the endpoint is the mock: `make up PROFILE=mocks`, then `docker compose --profile mocks logs ritesync-actions-mock`.
3. If the mock refuses every token with "signature doesn't verify", it couldn't read Aegis's keys. Check `AEGIS_JWKS_URL`, and that `http://localhost:8000/.well-known/jwks.json` lists a key.

## Kill switch during a call

**Signs.** The kill switch went on while an incident was **Executing**.

**What happens.** Calls that start after the switch flips are refused at their last check. A call the product had already accepted keeps running on the product, and Aegis follows it to the end.

If a retry finds that a call may already have reached the product but the gate now refuses, Aegis fails the action, reason `interrupted_after_call`, instead of calling again.

**Do.** Ask the product team whether the action ran, using the execution id or the Idempotency-Key on the incident's Action panel. Then categorise the resolution record.

## Signing key missing

**Signs.** Incidents show "Not run: Aegis has no key to sign the action with". `/.well-known/jwks.json` returns no keys. The worker log says "No signing key at …".

**Do.**
- **LOCAL_STACK:** `make keys` (or `make up`). The backend and worker read the key at each use, so no restart is needed.
- **Staging and production:** the local key file is refused there by design (decision E5). The vault signer must be configured; ask Platform.

Rotating the key: products cache Aegis's keys and fetch them again when they see an unknown key id. Set a new `ACTION_SIGNING_KEY_ID` along with the new key.

## Approval stuck pending

**Signs.** An approval stays **Awaiting a decision**. After 4 hours it is marked **Needs attention** (`APPROVAL_ESCALATED`); after 24 hours it expires and the incident goes back to Open.

**Do.**
1. Find someone with an approver role (Admin, Operator, On-Call) who didn't raise the incident.
2. If a decision was sent but the page says "being recorded", Core may be down; see the Phase 1 runbook's *Core down*. Nothing is recorded twice: the first decision recorded wins.
3. To drop it, close the incident with a reason. That cancels the approval.

## Sign-in and sessions

**Signs and what they mean.**
- **"Your session expired":** 30 minutes without a click or key press, or 12 hours in all (BR-AUTH-05). The console's polling doesn't keep a session alive.
- **"Confirm it's you":** approving, releasing the kill switch and resuming an agent need a sign-in from the last 15 minutes (BR-AUTH-06). Mock sign-in confirms in place; Entra signs in again and comes back.
- **"Your account has no Aegis role":** none of the person's Entra groups is in `ENTRA_ROLE_GROUPS`.
- **403 `CSRF_FAILED` from a script:** scripts sign in with a mock bearer token (mock mode only), not a session cookie.

**Do.** Sessions live in Redis, which deletes them by itself an hour after they end. To sign someone out everywhere:

```powershell
docker compose exec backend python -m app.cli sign-out --email someone@rite.digital --reason "Laptop lost" --by you@rite.digital
```

This is audited as `AUTH_SESSIONS_REVOKED`.

## Redis down

**Signs.** Signing in, and every request from a signed-in console, answers 503 `SESSIONS_UNAVAILABLE`. `make ps` shows `aegis-redis` unhealthy.

**What happens meanwhile.** Nobody is let in; sign-in fails closed. Workflows, approvals already decided, and the executor carry on: they don't use sessions. Scripts using mock bearer tokens still work in LOCAL_STACK.

**Do.**
1. `docker compose logs --tail 100 redis`, then `docker compose restart redis`.
2. Redis keeps sessions on disk (its append-only file), so after a restart people are still signed in.
