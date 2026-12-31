# Setting up sign-in

People sign in to Aegis with an email and password, with their Microsoft work account (Entra ID), or either: `SIGN_IN_METHODS`
in `.env` says which. Either way only the people an Admin adds under **Admin → People** get in, with the roles the Admin gives
them. Entra says who someone is; it never decides what they may do.

The session lasts 30 minutes without activity, and 12 hours at most. Approving a plan, releasing the kill switch, resuming an
agent, changing AI models and managing people need a sign-in from the last 15 minutes, so the console asks the person to confirm
it's them: their password again, or a trip through Microsoft.

## 1. The first Admin

Nobody is set up in advance except one Admin, from `.env`:

```
ADMIN_EMAIL=you@rite.digital
ADMIN_NAME=Your Name
ADMIN_INITIAL_PASSWORD=<12 or more characters>
```

The backend adds them as it starts, whenever there is no active Admin (`python -m app.cli first-admin`), and writes it to the
audit ledger. Their initial password works once: the first sign-in with it asks for a new one, which only they know. With
`APP_ENV=production` the backend refuses to start on the example password.

If every Admin is ever turned off, restarting the backend brings `ADMIN_EMAIL` back as an Admin, again with the initial password
to be replaced at the first sign-in.

## 2. People, roles and passwords

Under **Admin → People** an Admin:

- **adds someone**: their email, name and roles. With password sign-in on, Aegis gives the Admin a one-time link to hand to the
  person (valid `PASSWORD_LINK_HOURS`, once). The person opens it and chooses their own password; the Admin never sees one.
- **changes their roles or name**, or **turns them off**. Their sessions end at once, so the change applies at their next
  sign-in. The last active Admin can't be turned off or lose the role.
- **resets their password**: the old one stops working and their sessions end; the Admin hands on the new one-time link.

Signed in, anyone changes their own password from their account menu (it asks for the current one; their other sessions end).

| Role | Can |
|---|---|
| Admin | Everything, including People, releasing the kill switch, resuming agents and changing AI models |
| Operator | Raise, close and categorise incidents; approve plans; stop automation |
| OnCall | Approve plans; stop automation |
| SecOps | Approve plans; stop automation |
| CodeOwner | Approve plans |

Who approves is the `APPROVAL_ROLES` setting (all five by default).

Passwords are kept only as scrypt hashes, and one-time links only as their SHA-256. A password needs `PASSWORD_MIN_LENGTH`
characters and mustn't be the email. After `SIGN_IN_MAX_FAILURES` wrong passwords in a row the account is locked for
`SIGN_IN_LOCK_MINUTES` (audited as ACCOUNT_LOCKED); an Admin's reset unlocks it.

## 3. Microsoft Entra ID (optional)

To let people sign in with Microsoft, add `microsoft` to `SIGN_IN_METHODS` (`["password","microsoft"]`, or `["microsoft"]`
alone) and register the app. The backend runs the whole sign-in, so the browser never holds a token:

```
Browser ─► /api/v1/auth/login ─► Microsoft ─► /api/v1/auth/callback ─► back to the console
                                                 │
                                                 ├─ checks the ID token (signature, tenant, app, nonce)
                                                 ├─ finds the person by email among those an Admin added
                                                 ├─ reads their profile and photo from Microsoft Graph (once)
                                                 └─ starts a session in Redis; the browser gets one HttpOnly cookie
```

In the Azure portal, under **Microsoft Entra ID → App registrations → New registration**:

1. **Name:** "Aegis" (or "Aegis – <client>"). **Supported account types:** this organisation only.
2. **Redirect URI:** platform **Web** (not "Single-page application": the backend exchanges the code with a client secret).
   The address is the console's own address plus `/api/v1/auth/callback`, for example
   `https://aegis.rite.digital/api/v1/auth/callback`. Add `http://localhost:<FRONTEND_PORT>/api/v1/auth/callback` only on a
   development registration.
3. **Certificates & secrets → New client secret.** Copy the value into `ENTRA_CLIENT_SECRET` and note the expiry date: sign-in
   stops working when it expires.
4. **API permissions:** Microsoft Graph, delegated: `openid`, `profile`, `email`, `User.Read`. Grant admin consent, so people
   aren't asked one by one.
5. **Front-channel logout URL** (optional): the console's address. Signing out of Aegis also signs out of Entra.

Then in `.env`:

```
SIGN_IN_METHODS=["password","microsoft"]
ENTRA_TENANT_ID=<Directory (tenant) ID>
ENTRA_CLIENT_ID=<Application (client) ID>
ENTRA_CLIENT_SECRET=<the secret's value>
ENTRA_REDIRECT_URI=https://<console address>/api/v1/auth/callback
```

Add each person under People with the email they sign in to Microsoft with. Someone signing in with Microsoft who isn't there is
turned away ("hasn't been added to Aegis").

## 4. Everything else in `.env`

```
SESSION_SECRET=<python -c "import secrets; print(secrets.token_urlsafe(48))">
SESSION_COOKIE_SECURE=true
```

Redis must be running (`REDIS_*`): it holds the sessions, and with Redis down nobody can sign in (the API answers 503). With
`APP_ENV=production` the backend refuses to start on the example secrets.

The console must be served on the same address as `/api` (the web console's nginx does this), because the session cookie is
host-only and the callback redirects within the site.

## 5. Check it

1. Open the console and sign in as `ADMIN_EMAIL` with the initial password. Choose a new one when asked, then sign in with it.
2. Under **People**, add someone, copy their link and open it in a private window. Choose a password and sign in as them.
3. With Microsoft on: choose **Sign in with Microsoft**. You come back signed in, and your name and role are top right. Your
   account card shows your job title, department, manager and photo from the directory; if they're missing, `User.Read` wasn't
   consented. Sign-in still works without them.
4. Approve something more than 15 minutes after signing in. You're asked to confirm it's you once.

## What a Microsoft sign-in error means

The console shows these after a failed sign-in (`/?signin_error=…`); each is also in the audit ledger.

| Code | Cause | Fix |
|---|---|---|
| `NOT_A_PERSON` | Nobody with that email was added under People, or they were turned off | Add them, or turn them back on |
| `NO_EMAIL` | Entra sent no username for the account | Check the account has a user principal name |
| `WRONG_TENANT` | An account from another tenant | Sign in with the organisation's account |
| `TOKEN_EXCHANGE_FAILED` | The secret is wrong or expired, or the redirect URI doesn't match | Check `ENTRA_CLIENT_SECRET` and `ENTRA_REDIRECT_URI` against the registration |
| `STATE_MISSING` / `STATE_EXPIRED` | The sign-in took over 10 minutes, or started in another browser | Try again |
| `ENTRA_UNREACHABLE` | The backend can't reach login.microsoftonline.com | Allow outbound HTTPS to Microsoft |

## Adding people from the company directory

The same Entra app finds people for **People > Add someone**. With the app's own sign-in (client credentials) Aegis reads the
directory through Microsoft Graph, so an Admin searches by name or email, picks the person, and only people who are really in
the directory can be added, under the directory's name and address. Only people added there can sign in with Microsoft.

Needs, on the Entra app registration:

- **Application permission `User.Read.All`** for Microsoft Graph, with admin consent (the same permission the other Rite apps use to look people up).
- The **Web redirect URIs** the console signs in through: `https://<console address>/api/v1/auth/callback`, for example
  `https://aegis.rite.digital/api/v1/auth/callback` and, for local work, `http://localhost:5173/api/v1/auth/callback`.

With no Entra settings, People falls back to typing an email and a name by hand.
