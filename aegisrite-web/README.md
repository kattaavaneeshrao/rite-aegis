# aegisrite-web

The web console of **Aegis**, Rite's operations and self-healing service. The backend is in
[aegisrite-service](https://github.com/RiteProductsPlatform/aegisrite-service). The console calls it at `/api/v1`.

The console is the approved design prototype built as a React app. The prototype itself is in the Git history
(`git show 1023f9d:prototype/aegis-console-prototype.html`):
- **Same look:** its stylesheet is used as is (`src/styles/console.css`), along with its icons, markup and class names.
- **Real data only:** every page shows what the backend answers. When a call fails, the page shows the failure where the
  data would be. It never shows sample data, and never treats a failed change as done.
- **Missing APIs are named:** a page whose backend doesn't exist yet says which APIs it needs.

## Run it

**In Docker, with everything else:** clone this repository beside aegisrite-service, then run `make up` there (or here,
which runs it there). Its stack builds the console from this folder (its `AEGIS_WEB_DIR`) and serves it on
http://localhost:5173. In the image, nginx serves the console and passes `/api` to the backend; Ask Aegis's answers stream
through it unbuffered.

**For development:** copy `.env.example` to `.env`, which says where the backend is for `npm run dev`. Never commit `.env`.

```
make install   # the exact dependencies (package-lock.json)
make dev       # http://localhost:5173, calling AEGIS_BACKEND_URL through Vite's proxy (stop the stack's console first)
make check     # typecheck, unit tests and a production build
make up        # the whole stack, this console included (aegisrite-service's make up)
```

Signing in is the backend's: Microsoft (Entra ID), or a local sign-in in development. The browser holds only the session
cookie. Changes carry the session's CSRF token, and the steps that need it (releasing the kill switch, changing an
environment, AI models) ask the person to sign in again first.

## What's where

| Path | What it holds |
|---|---|
| `src/api/` | The API client and the backend's shapes. `client.ts` throws on every failure; `stream()` reads Ask Aegis's one-event-per-line answers. |
| `src/session.tsx`, `src/console.tsx` | Who is signed in and what they may do, and the application and environment every page follows. |
| `src/shell/` | The rail, top bar, ticker and kill switch. |
| `src/pages/` | One file per page of the prototype. |
| `src/map/` | The System Map canvas and its draft editor. |
| `src/apps/setup.ts` | How far an environment is set up, read from its saved map. |
| `src/ask/` | The Ask Aegis panel. It helps set up the map while an Admin edits one. |
| `src/ui/` | The prototype's building blocks (chips, dialogs, toasts) and display preferences. |

Pages, by the rail's groups:
- **Operate:** Dashboard, Incidents & Approvals, System Map, System Health, Shift Reports.
- **Review:** Detection Review, Security (findings of Aegis's own checks, their coverage and what people decided).
- **Admin:** Applications & Environments (with each environment's setup), Agents & AI Models, Governance, Catalog, Audit
  Ledger.
- **Sandbox:** Demo Controls. It's for Admins only, and off in production.

Code fixes (the SDLC service): an incident whose fault needs a code change shows a **Code fix** section on its page. A person approves
or rejects the code fix there (a recent sign-in, and not the person who raised it); after that it shows the status and round, the
merge request, the diff, the tests and findings, the step log and any open question, and a person can answer, ask for changes or
cancel. The Agents page groups the four SDLC agents, and each AI model carries a "fit for coding" mark an Admin sets.
