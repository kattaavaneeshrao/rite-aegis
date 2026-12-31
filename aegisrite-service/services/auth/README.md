# aegis-auth: Microsoft sign-in for Aegis

A small FastAPI service that signs people in with their Rite Microsoft account and issues **the access token the Aegis backend
already verifies**, so the backend needs no change to accept it. Ported from the Aegis console's sign-in service in the
RiteSentinel repository (`auth/`), which runs against the same Entra app registration RiteChat uses.

```
Browser (MSAL) ──► Microsoft Entra ──► back with an access token
      │
      └─ POST /auth/microsoft {access_token} ──► aegis-auth ──► Microsoft Graph: is the token real? is the account enabled?
                                                     │            what is their profile, manager and photo?
                                                     ▼
              {access_token (Aegis JWT), roles, profile} ──► the web app sends it as  Authorization: Bearer ...  to /api/*
```

## What it checks, in order (each failure is a plain sentence)

1. The Microsoft token was issued by this tenant, for this app (`tid`, `azp`), and Microsoft accepts it (Graph `/me`).
2. The e-mail ends with `ALLOWED_DOMAIN` (`rite.digital`).
3. The person exists in the directory, is the same object Graph returned, and the account is **enabled**.

Then it stores the profile and photo (refreshed every 12 h), writes the attempt to the sign-in audit, and returns the token.

## Roles

The backend's roles are `Admin`, `Operator`, `CodeOwner`. They come from three e-mail lists (`ADMIN_EMAILS`, `OPERATOR_EMAILS`,
`CODEOWNER_EMAILS`); a person gets **every** role whose list they are on (an Operator who is also a CodeOwner gets both).
Anyone else at the domain gets `DEFAULT_ROLE` (default `Operator`). Role-based access control beyond these lists comes later.

## The token (the contract with the backend)

`{sub: e-mail, roles: [...], iat, exp, iss: "aegis-auth", name}` signed HS256 with `JWT_SECRET`, the same format as
`create_access_token` in `backend/app/core/security.py`. **Set `JWT_SECRET` and `JWT_ALGORITHM` to the same values here and in the
backend.** `tests/test_token.py` checks our tokens with a plain HS256 decode, as the backend does. The response also carries the
backend's `TokenResponse` fields (`access_token`, `token_type`, `expires_in_minutes`, `user_email`, `roles`) plus `profile`.

The service refuses to start once the Azure values are set without a real `JWT_SECRET` (32+ characters, RFC 7518 section 3.2):
a token signed with an empty or short secret could be forged.

## API

| Endpoint | What |
|---|---|
| `GET /auth/config` | public: `microsoft` or `unconfigured`, and the (non-secret) values MSAL needs |
| `POST /auth/microsoft` | the browser's MSAL access token in; the Aegis token and profile out |
| `GET /auth/me` | the profile (`Authorization: Bearer <Aegis token>`) |
| `GET /auth/photo` | the picture (same header; the web app fetches it as a blob and shows it) |
| `POST /auth/logout` | records the sign-out (BR-AUTH-08); the web app then forgets the token |
| `GET /healthz` | liveness |

Serve it on the same origin as the web app under `/auth/*` and the backend under `/api/*` (no CORS needed).

## Run

```bash
cd services/auth
cp .env.example .env             # fill in the Azure values, the role lists and JWT_SECRET (never commit .env)
uv sync && uv run pytest         # 35 tests, no network: Microsoft is faked
uv run uvicorn aegis_auth.main:app --port 8100
docker build -t aegis-auth . && docker run --env-file .env -p 8100:8100 -v auth_data:/data aegis-auth
```

The container needs outbound internet to reach `login.microsoftonline.com` and `graph.microsoft.com`.

## Azure (what the administrator does once)

In the app registration, under **Authentication → Single-page application**, add the web app's address (for example
`https://aegis.rite.digital`) as a redirect URI. It must be the **Single-page application** platform, not "Web". The permissions
already granted for RiteChat are enough (`User.Read` delegated, `User.Read.All` application).

## What is not here yet

- **Revocation.** Tokens are stateless and short-lived (`ACCESS_TOKEN_EXPIRE_MINUTES`, 60 by default), like the backend's own, so a
  disabled employee keeps access until the token expires. Add a deny-list the backend checks if that is not acceptable.
- **The audit ledger.** Sign-ins go to this service's own `sign_ins` table. Feeding them into the backend's hash-chained ledger
  (BR-AUTH-08) needs a call from this service to the backend.
- **A role-management screen.** Roles live in `.env`.
