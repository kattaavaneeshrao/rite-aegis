"""Microsoft Graph and Entra calls. Ported from RiteChat's `azure_service`, with the same three steps:

1. the user's own access token (from MSAL in the browser) is proven by asking Graph `/me` with it;
2. the directory is then asked, with this app's own identity (client credentials), whether the account exists and
   is enabled, and for its profile fields and photo;
3. nothing the browser says about who the user is is believed without step 1.

A token that Graph rejects is `None`; Graph being unreachable raises `GraphUnavailable`, so the caller can tell the
browser to retry instead of telling a valid user they were refused.
"""

from __future__ import annotations

import base64
import json
import logging
import threading
import time
from typing import Any

import httpx

from aegis_auth.config import Settings

log = logging.getLogger("aegis_auth.graph")

# Fields RiteChat already reads in production, then a few more for the profile card. If Graph refuses the wider
# list (a property the app has no consent for), the narrow one is used, so sign-in never depends on the extras.
PROFILE_CORE = (
    "id,displayName,mail,userPrincipalName,accountEnabled,jobTitle,employeeId,department,mobilePhone,officeLocation"
)
PROFILE_WIDE = PROFILE_CORE + ",givenName,surname,companyName,city,country,businessPhones,employeeType"


class GraphUnavailable(RuntimeError):
    """Microsoft could not be reached or answered with a server error."""


def _claims(token: str) -> dict[str, Any]:
    parts = token.split(".")
    if len(parts) != 3:
        return {}
    try:
        raw = parts[1] + "=" * (-len(parts[1]) % 4)
        data = json.loads(base64.urlsafe_b64decode(raw))
    except (ValueError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


class GraphClient:
    def __init__(self, settings: Settings, http: httpx.Client | None = None) -> None:
        self.s = settings
        self.http = http or httpx.Client(timeout=10.0)
        self._lock = threading.Lock()
        self._app_token = ""
        self._app_token_exp = 0.0

    # ------------------------------------------------------------------ this app's own identity

    def app_token(self) -> str:
        with self._lock:
            if self._app_token and time.time() < self._app_token_exp - 60:
                return self._app_token
            try:
                r = self.http.post(
                    f"{self.s.login_base_url}/{self.s.azure_tenant_id}/oauth2/v2.0/token",
                    data={
                        "client_id": self.s.azure_client_id,
                        "client_secret": self.s.azure_client_secret.get_secret_value(),
                        "scope": "https://graph.microsoft.com/.default",
                        "grant_type": "client_credentials",
                    },
                )
            except httpx.HTTPError as e:
                raise GraphUnavailable(f"token endpoint unreachable: {type(e).__name__}") from e
            if r.status_code >= 500:
                raise GraphUnavailable(f"token endpoint answered HTTP {r.status_code}")
            if r.status_code != 200:
                # A wrong secret is a configuration fault, not a user error: say so in the log, never the secret.
                err = r.json().get("error", "") if r.content else ""
                log.error("Microsoft refused the app's own sign-in: HTTP %s %s", r.status_code, err)
                raise GraphUnavailable("the app registration was refused by Microsoft")
            body = r.json()
            self._app_token = body["access_token"]
            self._app_token_exp = time.time() + int(body.get("expires_in", 300))
            return self._app_token

    def _get(self, path: str, *, token: str, **kw: Any) -> httpx.Response:
        try:
            return self.http.get(f"{self.s.graph_base_url}{path}", headers={"Authorization": f"Bearer {token}"}, **kw)
        except httpx.HTTPError as e:
            raise GraphUnavailable(f"Graph unreachable: {type(e).__name__}") from e

    # ------------------------------------------------------------------ step 1: the user's token

    def verify_user_token(self, access_token: str) -> dict[str, Any] | None:
        """The user's own profile from Graph `/me`, or None when the token is not valid for this app."""
        c = _claims(access_token)
        # Extra pins on top of Graph's own check: a token minted in another tenant, or for another app, is refused.
        if c.get("tid") != self.s.azure_tenant_id:
            return None
        if (c.get("azp") or c.get("appid")) != self.s.azure_client_id:
            return None
        r = self._get("/me", token=access_token, params={"$select": "id,displayName,mail,userPrincipalName"})
        if r.status_code >= 500:
            raise GraphUnavailable(f"Graph answered HTTP {r.status_code}")
        if r.status_code != 200:
            log.info("Graph /me refused the user's sign-in: HTTP %s", r.status_code)
            return None
        me: dict[str, Any] = r.json()
        return me

    # ------------------------------------------------------------------ step 2: the directory

    def directory_profile(self, user_id: str) -> dict[str, Any] | None:
        token = self.app_token()
        for select in (PROFILE_WIDE, PROFILE_CORE):
            r = self._get(f"/users/{user_id}", token=token, params={"$select": select})
            if r.status_code == 200:
                profile: dict[str, Any] = r.json()
                return profile
            if r.status_code == 404:
                return None
            if r.status_code >= 500:
                raise GraphUnavailable(f"Graph answered HTTP {r.status_code}")
            log.warning(
                "directory lookup (%s fields) failed: HTTP %s",
                "wide" if select == PROFILE_WIDE else "core",
                r.status_code,
            )
        return None

    def manager(self, user_id: str) -> dict[str, str] | None:
        """Best effort: a missing manager or a refusal just means the profile shows none."""
        try:
            r = self._get(
                f"/users/{user_id}/manager",
                token=self.app_token(),
                params={"$select": "displayName,mail,userPrincipalName"},
            )
        except GraphUnavailable:
            return None
        if r.status_code != 200:
            return None
        m = r.json()
        return {
            "name": m.get("displayName") or "",
            "email": (m.get("mail") or m.get("userPrincipalName") or "").lower(),
        }

    def photo(self, user_id: str, *, timeout: float = 4.0) -> tuple[bytes, str] | None:
        """The photo as (bytes, content type); None when there is none or it could not be fetched in time."""
        try:
            r = self._get(f"/users/{user_id}/photo/$value", token=self.app_token(), timeout=timeout)
        except GraphUnavailable:
            return None
        if r.status_code != 200 or not r.content:
            if r.status_code != 404:  # 404 = no photo set, which is normal
                log.warning("photo fetch failed: HTTP %s", r.status_code)
            return None
        ctype = r.headers.get("content-type", "image/jpeg").split(";")[0].strip()
        return (r.content, ctype if ctype.startswith("image/") else "image/jpeg")
