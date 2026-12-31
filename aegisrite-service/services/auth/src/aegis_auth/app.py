"""The sign-in API. Same-origin behind the gateway (`/auth/*`); the backend stays at `/api/*`.

    GET  /auth/config      public: is Microsoft sign-in on, and the (non-secret) values the browser needs for MSAL
    POST /auth/microsoft   the browser's MSAL access token in; the Aegis access token (and the profile) out
    GET  /auth/me          the signed-in person's profile        (Authorization: Bearer <Aegis access token>)
    GET  /auth/photo       their profile picture                 (same header; the web app fetches it as a blob)
    POST /auth/logout      records the sign-out; the web app then forgets the token
    GET  /healthz

The access token is a JWT in exactly the format the Aegis backend verifies (`sub`, `roles`, `iss`, ...), so the backend
accepts it with no change as long as JWT_SECRET and JWT_ALGORITHM match.
"""

from __future__ import annotations

import logging
import time
from collections import defaultdict, deque
from typing import Any

import jwt
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request, Response
from pydantic import BaseModel

from aegis_auth.config import Settings, get_settings
from aegis_auth.graph import GraphClient, GraphUnavailable
from aegis_auth.roles import issue_access_token, read_access_token, roles_for
from aegis_auth.store import Store

log = logging.getLogger("aegis_auth")
LOGIN_SCOPES = ["User.Read"]


class MicrosoftLogin(BaseModel):
    access_token: str


class SignInLimiter:
    """At most `limit` sign-in attempts a minute per client address."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.hits: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        q = self.hits[key]
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= self.limit:
            return False
        q.append(now)
        return True


def create_app(
    settings: Settings | None = None, graph: GraphClient | None = None, store: Store | None = None
) -> FastAPI:
    s = settings or get_settings()
    app = FastAPI(title="Aegis sign-in", docs_url=None, redoc_url=None, openapi_url=None)
    db = store or Store(s.database_path)
    ms = graph or GraphClient(s)
    limiter = SignInLimiter(s.sign_in_limit_per_minute)

    def client_ip(request: Request) -> str:
        if s.trust_proxy_headers:
            fwd = request.headers.get("x-forwarded-for", "")
            if fwd:
                return fwd.split(",")[0].strip()
        return request.client.host if request.client else "unknown"

    def json_only(request: Request) -> None:
        """A page on another site cannot send JSON without a pre-flight, so this also stops cross-site posts."""
        if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
            raise HTTPException(415, "Send JSON (Content-Type: application/json).")
        origin = request.headers.get("origin")
        host = request.headers.get("host")
        if origin and host and origin.split("://", 1)[-1] != host:
            raise HTTPException(403, "Cross-site request refused.")

    def claims_of(request: Request) -> dict[str, Any]:
        header = request.headers.get("authorization", "")
        if not header.lower().startswith("bearer "):
            raise HTTPException(401, "Not signed in.")
        try:
            return read_access_token(header[7:].strip(), s)
        except jwt.PyJWTError as e:
            raise HTTPException(401, "Your sign-in is not valid or has expired. Please sign in again.") from e

    def profile_out(email: str, roles: list[str]) -> dict[str, Any]:
        u = db.get_user(email) or {}
        manager = {"name": u["manager_name"], "email": u.get("manager_email") or ""} if u.get("manager_name") else None
        return {
            "email": email,
            "name": u.get("display_name") or email.split("@")[0],
            "given_name": u.get("given_name"),
            "surname": u.get("surname"),
            "job_title": u.get("job_title"),
            "department": u.get("department"),
            "company": u.get("company"),
            "office_location": u.get("office_location"),
            "city": u.get("city"),
            "country": u.get("country"),
            "mobile_phone": u.get("mobile_phone"),
            "business_phone": u.get("business_phone"),
            "employee_id": u.get("employee_id"),
            "employee_type": u.get("employee_type"),
            "manager": manager,
            "roles": roles,
            "has_photo": bool(u.get("photo")),
        }

    def refresh_photo(email: str, user_id: str) -> None:
        try:
            db.set_photo(email, ms.photo(user_id))
        except Exception:  # a background refresh must never take the app down
            log.exception("photo refresh failed for %s", email)

    # ------------------------------------------------------------------ routes

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/auth/config")
    def config() -> dict[str, Any]:
        if not s.configured:
            return {"mode": "unconfigured"}
        return {
            "mode": "microsoft",
            "client_id": s.azure_client_id,
            "tenant_id": s.azure_tenant_id,
            "authority": f"{s.login_base_url}/{s.azure_tenant_id}",
            "scopes": LOGIN_SCOPES,
            "allowed_domain": s.allowed_domain,
        }

    @app.post("/auth/microsoft")
    def microsoft_login(body: MicrosoftLogin, request: Request, _: None = Depends(json_only)) -> dict[str, Any]:
        if not s.configured:
            raise HTTPException(503, "Microsoft sign-in is not configured on this server.")
        ip = client_ip(request)
        if not limiter.allow(ip):
            raise HTTPException(429, "Too many sign-in attempts. Wait a minute and try again.")

        def deny(code: int, message: str, email: str | None = None, reason: str = "") -> HTTPException:
            db.log_sign_in(email, "denied", reason or message, ip)
            return HTTPException(code, message)

        try:
            me = ms.verify_user_token(body.access_token)
            if not me:
                raise deny(
                    401, "Your Microsoft sign-in could not be verified. Please sign in again.", None, "token not valid"
                )
            email = (me.get("mail") or me.get("userPrincipalName") or "").strip().lower()
            if not email:
                raise deny(400, "Your Microsoft profile has no e-mail address.", None, "no e-mail")
            if not email.endswith(f"@{s.allowed_domain}"):
                raise deny(403, f"Only @{s.allowed_domain} accounts can sign in.", email, "domain not allowed")

            directory = ms.directory_profile(me["id"])
            if not directory:
                raise deny(403, "Your account was not found in the company directory.", email, "not in directory")
            if directory.get("id") != me["id"]:
                raise deny(403, "Your account could not be matched in the company directory.", email, "id mismatch")
            if not directory.get("accountEnabled", False):
                raise deny(403, "Your company account is disabled.", email, "account disabled")
        except GraphUnavailable as e:
            log.warning("sign-in could not be checked: %s", e)
            db.log_sign_in(None, "error", str(e)[:200], ip)
            raise HTTPException(
                503, "Microsoft could not be reached to check your sign-in. Try again in a moment."
            ) from e

        manager = ms.manager(me["id"])
        db.upsert_user(
            email,
            {
                "object_id": me["id"],
                "display_name": directory.get("displayName") or me.get("displayName") or email,
                "given_name": directory.get("givenName"),
                "surname": directory.get("surname"),
                "job_title": directory.get("jobTitle"),
                "department": directory.get("department"),
                "company": directory.get("companyName"),
                "office_location": directory.get("officeLocation"),
                "city": directory.get("city"),
                "country": directory.get("country"),
                "mobile_phone": directory.get("mobilePhone"),
                "business_phone": (directory.get("businessPhones") or [None])[0],
                "employee_id": directory.get("employeeId"),
                "employee_type": directory.get("employeeType"),
                "manager_name": manager["name"] if manager else None,
                "manager_email": manager["email"] if manager else None,
            },
        )
        if db.photo_is_stale(email, s.photo_refresh_hours):
            refresh_photo(email, me["id"])  # in the sign-in itself, with a 4 s cap, so the first screen already has it

        roles = roles_for(email, s)
        profile = profile_out(email, roles)
        token = issue_access_token(email, profile["name"], roles, s)
        db.log_sign_in(email, "ok", None, ip)
        # The first five fields are the backend's own `TokenResponse`; `profile` is extra.
        return {
            "access_token": token,
            "token_type": "bearer",
            "expires_in_minutes": s.access_token_expire_minutes,
            "user_email": email,
            "roles": roles,
            "profile": profile,
        }

    @app.get("/auth/me")
    def me(request: Request, tasks: BackgroundTasks) -> dict[str, Any]:
        claims = claims_of(request)
        email = str(claims["sub"]).lower()
        u = db.get_user(email)
        if u and db.photo_is_stale(email, s.photo_refresh_hours):
            tasks.add_task(refresh_photo, email, u["object_id"])
        # roles are read from the lists now, so a changed list shows on the next call
        # (the token itself keeps its roles until it expires)
        return profile_out(email, roles_for(email, s))

    @app.get("/auth/photo")
    def photo(request: Request) -> Response:
        claims = claims_of(request)
        u = db.get_user(str(claims["sub"]).lower())
        if not u or not u.get("photo"):
            raise HTTPException(404, "No profile picture.")
        etag = f'"{int(u["photo_synced_at"] or 0)}"'
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers={"ETag": etag})
        return Response(
            u["photo"],
            media_type=u.get("photo_type") or "image/jpeg",
            headers={"ETag": etag, "Cache-Control": "private, max-age=300"},
        )

    @app.post("/auth/logout")
    def logout(request: Request, _: None = Depends(json_only)) -> dict[str, bool]:
        """Tokens are stateless, so this records the sign-out (BR-AUTH-08) and the web app forgets the token."""
        claims = claims_of(request)
        db.log_sign_in(str(claims["sub"]).lower(), "sign-out", None, client_ip(request))
        return {"ok": True}

    return app
