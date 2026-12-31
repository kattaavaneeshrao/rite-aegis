"""Sign-in with Microsoft Entra ID over OpenID Connect (TRD 16.1, decision E4).

The authorisation code flow with PKCE, run by the API (a backend-for-frontend): the browser
never sees a token. `state`, `nonce` and the PKCE verifier travel in a short-lived cookie,
signed with SESSION_SECRET, so the callback can check them without server-side storage.

The ID token is checked against Entra's published keys: signature (RS256), issuer (this
tenant), audience (this app), expiry and nonce. Entra says who the person is, not what they may
do: the callback lets in only someone an Admin added to Aegis, with the roles the Admin gave
them (story A-02, BR-AUTH-02).

The code exchange also asks for Graph's `User.Read`. The resulting access token is used once,
during the callback, to read the person's directory profile and photo into their session
(services/directory.py, console plan C1); it is never stored.

Built to the standard, and tested here against a stand-in for Entra. It is tried against Entra
itself once the app registration exists.
"""

import base64
import hashlib
import hmac
import json
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx
import jwt

from app.core.config import settings

AUTHORITY = "https://login.microsoftonline.com"
STATE_COOKIE = "__Host-aegis_oidc" if settings.session_cookie_secure else "aegis_oidc"
STATE_LIFETIME_SECONDS = 600
SCOPES = "openid profile email User.Read"


class SignInError(Exception):
    """Sign-in failed. `code` is recorded in the audit ledger; the message is shown."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class SignInState:
    state: str
    nonce: str
    verifier: str
    return_to: str
    step_up: bool
    expires_at: int


@dataclass(frozen=True)
class EntraIdentity:
    subject: str
    email: str
    name: str
    auth_time: int
    # Graph access token for the directory read during the callback; never stored.
    graph_token: str | None = None


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def pkce_pair() -> tuple[str, str]:
    """A PKCE code verifier and its S256 challenge (RFC 7636)."""
    verifier = secrets.token_urlsafe(48)
    challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def safe_return_path(path: str | None) -> str:
    """Only a path on this site, so sign-in can't be used to redirect elsewhere."""
    if not path or not path.startswith("/") or path.startswith("//") or "\\" in path:
        return "/"
    parts = urlsplit(path)
    if parts.scheme or parts.netloc:
        return "/"
    return path


def new_sign_in_state(return_to: str | None, *, step_up: bool) -> SignInState:
    verifier, _ = pkce_pair()
    return SignInState(
        state=secrets.token_urlsafe(24),
        nonce=secrets.token_urlsafe(24),
        verifier=verifier,
        return_to=safe_return_path(return_to),
        step_up=step_up,
        expires_at=int(time.time()) + STATE_LIFETIME_SECONDS,
    )


def challenge_for(verifier: str) -> str:
    return _b64url(hashlib.sha256(verifier.encode("ascii")).digest())


def _sign(payload: str) -> str:
    return hmac.new(
        settings.session_secret.encode(), f"oidc:{payload}".encode(), hashlib.sha256
    ).hexdigest()


def encode_state(state: SignInState) -> str:
    payload = _b64url(json.dumps(state.__dict__, separators=(",", ":")).encode())
    return f"{payload}.{_sign(payload)}"


def decode_state(cookie: str | None, returned_state: str | None) -> SignInState:
    """The sign-in state from its cookie, checked against what Entra sent back."""
    if not cookie or "." not in cookie:
        raise SignInError("STATE_MISSING", "The sign-in took too long or started elsewhere")
    payload, signature = cookie.rsplit(".", 1)
    if not hmac.compare_digest(_sign(payload), signature):
        raise SignInError("STATE_INVALID", "The sign-in state was tampered with")
    data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    state = SignInState(**data)
    if state.expires_at < time.time():
        raise SignInError("STATE_EXPIRED", "The sign-in took too long; please try again")
    if not returned_state or not hmac.compare_digest(state.state, returned_state):
        raise SignInError("STATE_MISMATCH", "The sign-in answer doesn't match this browser")
    return state


class EntraClient:
    def __init__(
        self,
        *,
        tenant_id: str,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.tenant_id = tenant_id
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri
        self._transport = transport

    @classmethod
    def from_settings(cls) -> "EntraClient":
        return cls(
            tenant_id=settings.entra_tenant_id,
            client_id=settings.entra_client_id,
            client_secret=settings.entra_client_secret,
            redirect_uri=settings.entra_redirect_uri,
        )

    @property
    def issuer(self) -> str:
        return f"{AUTHORITY}/{self.tenant_id}/v2.0"

    def authorize_url(self, state: SignInState) -> str:
        query = {
            "client_id": self.client_id,
            "response_type": "code",
            "redirect_uri": self.redirect_uri,
            "response_mode": "query",
            "scope": SCOPES,
            "state": state.state,
            "nonce": state.nonce,
            "code_challenge": challenge_for(state.verifier),
            "code_challenge_method": "S256",
        }
        if state.step_up:
            # Sign in again now, whatever Entra's own session says (BR-AUTH-06).
            query |= {"prompt": "login", "max_age": "0"}
        return f"{AUTHORITY}/{self.tenant_id}/oauth2/v2.0/authorize?{urlencode(query)}"

    def logout_url(self) -> str:
        parts = urlsplit(self.redirect_uri)
        home = f"{parts.scheme}://{parts.netloc}/"
        query = urlencode({"post_logout_redirect_uri": home})
        return f"{AUTHORITY}/{self.tenant_id}/oauth2/v2.0/logout?{query}"

    async def sign_in(self, code: str, state: SignInState) -> EntraIdentity:
        """Exchange the code and check the ID token: who the person is."""
        tokens = await self._post_form(
            f"{AUTHORITY}/{self.tenant_id}/oauth2/v2.0/token",
            {
                "grant_type": "authorization_code",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "code": code,
                "redirect_uri": self.redirect_uri,
                "code_verifier": state.verifier,
                "scope": SCOPES,
            },
        )
        id_token = tokens.get("id_token")
        if not isinstance(id_token, str):
            raise SignInError("NO_ID_TOKEN", "Entra returned no ID token")
        access_token = tokens.get("access_token")
        return await self.identity_from_id_token(
            id_token,
            nonce=state.nonce,
            access_token=access_token if isinstance(access_token, str) else None,
        )

    async def identity_from_id_token(
        self,
        id_token: str,
        *,
        nonce: str,
        access_token: str | None = None,
        on_claims: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> EntraIdentity:
        """Who an ID token says someone is, once it checks out: signed by this tenant's keys,
        for this app, with this sign-in's nonce. The browser sign-in (a single-page app, as the
        console's Microsoft button does) hands the token over after Entra's code exchange."""
        claims = await self.validate_id_token(id_token, nonce=nonce)
        if on_claims is not None:
            await on_claims(claims)
        email = str(claims.get("preferred_username") or claims.get("email") or "")
        if not email:
            raise SignInError("NO_EMAIL", "Entra returned no username for this account")
        return EntraIdentity(
            subject=str(claims.get("oid") or claims["sub"]),
            email=email.lower(),
            name=str(claims.get("name") or email),
            auth_time=int(claims.get("auth_time") or claims["iat"]),
            graph_token=access_token,
        )

    async def validate_id_token(self, id_token: str, *, nonce: str) -> dict[str, Any]:
        keys = await self._get_json(f"{AUTHORITY}/{self.tenant_id}/discovery/v2.0/keys")
        try:
            # The signing key is the tenant's key with the token's kid, and only RS256 is accepted:
            # the algorithm never comes from the token or the key set.
            kid = jwt.get_unverified_header(id_token).get("kid")
            key = next((k for k in jwt.PyJWKSet.from_dict(keys).keys if k.key_id == kid), None)
            if not kid or key is None:
                raise jwt.InvalidKeyError("no signing key of this tenant has the token's kid")
            claims: dict[str, Any] = jwt.decode(
                id_token,
                key.key,
                algorithms=["RS256"],
                audience=self.client_id,
                issuer=self.issuer,
                options={"require": ["exp", "iat", "aud", "iss"]},
            )
        except jwt.PyJWTError as exc:
            raise SignInError("INVALID_ID_TOKEN", f"The ID token was not valid: {exc}") from exc
        if not hmac.compare_digest(str(claims.get("nonce", "")), nonce):
            raise SignInError("NONCE_MISMATCH", "The ID token was not issued for this sign-in")
        if claims.get("tid") not in (None, self.tenant_id):
            raise SignInError("WRONG_TENANT", "The account belongs to another tenant")
        return claims

    async def _post_form(self, url: str, form: dict[str, str]) -> dict[str, Any]:
        try:
            async with httpx.AsyncClient(timeout=10, transport=self._transport) as client:
                response = await client.post(url, data=form)
        except httpx.HTTPError as exc:
            raise SignInError("ENTRA_UNREACHABLE", "Entra could not be reached") from exc
        body = response.json() if response.content else {}
        if response.status_code != 200 or not isinstance(body, dict):
            code = body.get("error", "token_error") if isinstance(body, dict) else "token_error"
            raise SignInError("TOKEN_EXCHANGE_FAILED", f"Entra refused the sign-in: {code}")
        return body

    async def _get_json(self, url: str) -> dict[str, Any]:
        try:
            async with httpx.AsyncClient(timeout=10, transport=self._transport) as client:
                response = await client.get(url)
            response.raise_for_status()
            body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise SignInError(
                "ENTRA_UNREACHABLE", "Entra's signing keys could not be read"
            ) from exc
        if not isinstance(body, dict):
            raise SignInError("ENTRA_UNREACHABLE", "Entra's signing keys were not readable")
        return body
