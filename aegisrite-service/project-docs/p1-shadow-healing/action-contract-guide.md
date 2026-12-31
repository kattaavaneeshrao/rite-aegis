# Implementing Aegis Actions in RiteSync

**For:** the RiteSync team implementing action A01 (re-queue table) in RiteSync's Backend API.
**Contract:** [contracts/action-endpoint.v1.yaml](../../contracts/action-endpoint.v1.yaml), OpenAPI 3.1, from TRD §15.5.
**Needed by:** the end of Aegis Phase 1. In Phase 2, Aegis starts calling it, after a person approves, or automatically once an environment is promoted.

## What you build

Three endpoints in the Backend API (port 9098):

| Call | Purpose |
|---|---|
| `POST /aegis/actions/A01` | Start re-queueing one table. Returns `202` with an `execution_id` at once |
| `GET /aegis/actions/executions/{execution_id}` | Report `running`, `succeeded` or `failed` |
| `GET /aegis/actions/A01/precondition?table=…` | Say whether re-queueing that table is safe right now |

A01's parameters are `table` (required) and `window` (optional, an ISO 8601 interval such as `2026-10-08T09:00Z/13:00Z`).

## Rules you must enforce

1. **Verify every token.**
   - It is a JWT signed by Aegis with Ed25519 (`alg: EdDSA`).
   - Fetch Aegis's public key set (JWKS) and pick the key by `kid`. Aegis publishes the key set in Phase 2.
   - Check `aud` is `RITESYNC`, `act` is the action in the path, and `exp` hasn't passed.
2. **Use each token once.** Store each `jti` until it expires, and refuse a repeat with `401 token_replayed`.
3. **Honour `Idempotency-Key`.**
   - The same key with the same request returns the same `execution_id` and does nothing new.
   - The same key with a different request is `409 idempotency_conflict`.
4. **Re-check the precondition yourself** before running, and refuse with `422 precondition_failed` if it no longer holds.
5. **Keep your own limits.** Aegis has limits too, but yours protect RiteSync if Aegis misbehaves.
6. **Answer errors as `application/problem+json`** with a `code` from the contract's list.

## Testing against the mock

Aegis ships a mock of this contract, so you can compare behaviour before Aegis can call you:

```
make up PROFILE=mocks      # the mock listens on RITESYNC_ACTIONS_MOCK_PORT (9098)
```

The mock implements A01 and checks everything above except signatures. Two scripted table names help with testing:
- `FAIL_ME`: the execution fails;
- `PRECONDITION_FAILS`: the precondition fails.

Its tests in `mocks/ritesync-actions/test_mock.py` show the expected answers.

## What we still need from you

The values in Aegis's pack for F01 and A01 are provisional (`backend/packs/ritesync/`). Please confirm or correct:
- **F01:** the signals and threshold, the entity it fires on, a sensible grouping window, and whether it fires repeatedly while a lock lasts or only once;
- **A01:** its precondition, how to verify it worked, and how to roll it back;
- **A04:** what it is. Aegis's plan expects it in Phase 2, but neither the BRD nor the TRD defines it.
