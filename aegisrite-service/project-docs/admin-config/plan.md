# Admin-configured Aegis: no sample data, everything set up in the console

**Decided 19 Oct 2026.** The user: "no mock fixes and all please. i want fully functional application without any
sample data plase. everything i need to configure as an admin and all."

Aegis now starts empty except for one Admin, from `.env`. That Admin sets up everything else in the console:
- the people and their roles;
- the applications and their environments;
- each environment's System Map;
- each application's rules, actions, log mapping, freshness schedule and knowledge;
- the AI models;
- the allowed actions.

Nothing loads by itself from files.

## What the user chose

| Question | Answer |
|---|---|
| What goes | Mock fixes, the stand-in AI model, replay and recorded cases, Demo Controls and Safe Mode, and every other sample data |
| Sign-in | Microsoft, or an email and password |
| The first Admin | Seeded for now; the Admin creates users and can reset their passwords |
| Rules and actions | The Admin defines them in the console |
| RiteSync's pack | An importable file; after import the database is the source of truth |
| Set up in the console | Rules and actions, log mapping and freshness, knowledge (runbooks, fault documents) |

## Stories

| Story | What | Backend | Console |
|---|---|---|---|
| A-01 | Removes the mock action endpoint, replay tooling, the F01 injector and the Demo API, Safe Mode and mock fixes, the `injected` mark, and the stand-in model kind (migration 0040). Tests keep their own doubles. | 399613c | c98ea01 |
| A-02 | Sign-in with a password or Microsoft, open only to people an Admin added (migration 0041). The first Admin comes from `.env`. People page, one-time password links, lockout, change your own password. Mock sign-in and bearer tokens are gone. | 9eeddf8 | adcad33 |
| A-03 | Rules and actions come from a pack file an Admin imports, with a dry run first, and are then edited in the Catalog. Registration adds U01/U02. Nothing loads at start. | 08025c6 | 809ac7b |
| A-04 | Log mapping and freshness schedule live in the database (migration 0042) and are edited in the Catalog. The signals service rebuilds on a change. | ea823e5 | 1825deb |
| A-05 | Knowledge: an Admin adds and removes runbooks and manuals in the knowledge base. A pack import, and each saved rule, sends fault documents there. | 408386f | 2115954 |

## Design calls made here, for the user to confirm

1. **Microsoft sign-in takes roles from Aegis, not from Entra groups.**
   - Someone signing in with Microsoft must be on the People list, which an Admin keeps. `ENTRA_ROLE_GROUPS` is gone.
   - The reason: one list of who may do what, kept in one place.
2. **Admins never set or see passwords.**
   - Adding someone, or resetting their password, gives the Admin a one-time link to hand on. It works once and lasts `PASSWORD_LINK_HOURS`.
   - The first Admin's password in `.env` also works once: the first sign-in asks for a new one.
3. **With no active Admin, restarting the backend brings `ADMIN_EMAIL` back as an Admin.**
   - Their initial password works again, once.
   - This is the way back in if every Admin is ever turned off.
4. **An import never disables anything.** Rules and actions an Admin added in the Catalog stay through any later import.
5. **Fault documents reach the knowledge base on a best-effort basis.**
   - If the knowledge base is down, the catalog is still saved, and the console says the documents weren't sent.
6. **Uploads to the knowledge base are capped.**
   - They reach the backend as base64 JSON, up to 10 MB, so no multipart dependency was added.

## Setting up from nothing

1. Set `ADMIN_EMAIL` and `ADMIN_INITIAL_PASSWORD` in `.env`, plus `SIGN_IN_METHODS` and, for Microsoft, `ENTRA_*`. Then run `make up`.
2. Sign in as that Admin and choose your own password.
3. **People**: add everyone, with their roles, and hand each their link.
4. **Applications & Environments**:
   - register the application;
   - add its environments;
   - draw each System Map: the Loki to read, the Action endpoint for approved fixes, the parts and their owners.
5. **Catalog**:
   - import its pack file (RiteSync's is `backend/packs/ritesync/RITESYNC.aegis-pack.json`), or add rules and actions one at a time;
   - check **Log mapping** and **Freshness**;
   - add runbooks under **Knowledge**.
6. **Agents & AI Models**: add a model and choose it for the Detection and Solution agents.
7. **Governance**: allow the application's actions. Set each environment's mode in its setup.

## Still to do

- Fine-grained permissions: every role can still approve, as decided on 18 Oct.
- The detection fallback still reads RiteSync's fault catalog and runbooks from files when the knowledge base is down. Applications set up only in the console have no fallback beyond their rules in the database.
- Nothing has been pushed yet: aegisrite-service `feature/console-apis` and aegisrite-web `feature/console-prototype`.
