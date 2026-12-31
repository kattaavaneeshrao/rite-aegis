"""Sign-in, sessions and sign-out (TRD 16.1; decisions D7, E3, E4; story A-02).

The console signs in through a session cookie, with an email and password, with Microsoft
Entra ID, or either (SIGN_IN_METHODS). Both only let in someone an Admin added under People,
with the roles the Admin gave them, and both create the same kind of session, so timeouts,
CSRF and fresh sign-in behave identically.

A password someone else set (the first Admin's, from .env) works once: signing in with it gives
a one-time link to choose a new one, not a session. People choose their passwords with the
one-time links an Admin hands out (`/auth/password-link`), and change them when signed in.
"""

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Query, Request, Response, status
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Auditor, Sessions, get_current_user, get_db, throttled
from app.core.config import ROLES, settings
from app.core.errors import AppError
from app.models.person import Person
from app.schemas.audit import AuditActor
from app.schemas.auth import (
    AuthConfig,
    CurrentUser,
    DirectoryProfileRead,
    LogoutResult,
    MicrosoftConfig,
    MicrosoftSignIn,
    MicrosoftStart,
    PasswordChange,
    PasswordConfirm,
    PasswordFromLink,
    PasswordLinkRead,
    PasswordSignIn,
    SessionInfo,
    SignInResult,
)
from app.schemas.common import APIResponse
from app.services import people, sso_nonce
from app.services.auth_audit import ANONYMOUS
from app.services.directory import DirectoryClient
from app.services.oidc import (
    STATE_COOKIE,
    STATE_LIFETIME_SECONDS,
    EntraClient,
    SignInError,
    decode_state,
    encode_state,
    new_sign_in_state,
)
from app.services.sessions import SESSION_COOKIE, StoredSession, cookie_settings, csrf_token_for

router = APIRouter(prefix="/auth", tags=["auth"])

Db = Annotated[AsyncSession, Depends(get_db)]
SignedIn = Annotated[CurrentUser, Depends(get_current_user)]


def get_entra_client() -> EntraClient:
    """Entra's sign-in endpoints; tests replace it with a stand-in."""
    return EntraClient.from_settings()


Entra = Annotated[EntraClient, Depends(get_entra_client)]


def get_directory_client() -> DirectoryClient:
    """Microsoft Graph, for the person's directory profile; tests replace it."""
    return DirectoryClient()


Directory = Annotated[DirectoryClient, Depends(get_directory_client)]


def _not_found() -> AppError:
    return AppError(status_code=status.HTTP_404_NOT_FOUND, code="NOT_FOUND", message="Not found")


def _no_session() -> AppError:
    return AppError(
        status_code=status.HTTP_401_UNAUTHORIZED,
        code="NO_SESSION",
        message="Sign in to the console first",
    )


def _session_info(row: StoredSession, raw: str) -> SessionInfo:
    return SessionInfo(
        email=row.email,
        name=row.name,
        roles=list(row.roles),
        provider=row.provider,
        auth_time=row.auth_time,
        idle_expires_at=row.idle_expires_at,
        absolute_expires_at=row.absolute_expires_at,
        step_up_minutes=settings.step_up_minutes,
        can_approve=any(role in settings.approver_roles for role in row.roles),
        csrf_token=csrf_token_for(raw),
    )


def _set_session_cookie(response: Response, raw: str) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        raw,
        max_age=settings.session_absolute_hours * 3600,
        **cookie_settings(),  # type: ignore[arg-type]
    )


async def _password_session(
    sessions: Sessions, person: Person, request: Request, response: Response
) -> tuple[str, StoredSession]:
    raw, row = await sessions.create(
        provider="password",
        subject=str(person.id),
        email=person.email,
        name=person.name,
        roles=list(person.roles),
        auth_time=datetime.now(UTC),
        replaces=request.cookies.get(SESSION_COOKIE),
    )
    _set_session_cookie(response, raw)
    return raw, row


@router.get("/config", response_model=APIResponse[AuthConfig])
async def auth_config() -> APIResponse[AuthConfig]:
    """How the console signs in. Public: the console asks before anyone has signed in."""
    return APIResponse(
        success=True,
        data=AuthConfig(
            methods=list(settings.sign_in_methods),
            roles=list(ROLES),
            password_min_length=settings.password_min_length,
            microsoft=MicrosoftConfig(
                tenant_id=settings.entra_tenant_id, client_id=settings.entra_client_id
            )
            if "microsoft" in settings.sign_in_methods
            else None,
        ),
    )


# --- Signing in with a password ---


def _passwords_only() -> None:
    if "password" not in settings.sign_in_methods:
        raise _not_found()


@router.post(
    "/login",
    response_model=APIResponse[SignInResult],
    dependencies=[Depends(throttled("login"))],
    responses={429: {"description": "Too many attempts; Retry-After says when"}},
)
async def password_login(
    body: PasswordSignIn,
    request: Request,
    response: Response,
    db: Db,
    sessions: Sessions,
    auditor: Auditor,
) -> APIResponse[SignInResult]:
    """Sign in with an email and password. A password someone else set gives a one-time link
    to choose a new one instead of a session. Wrong passwords are counted and recorded."""
    _passwords_only()
    email = people.normal_email(body.email)
    try:
        outcome = await people.check_password(db, email, body.password)
    except AppError as exc:
        await db.commit()  # keeps the count of wrong passwords, and any lock
        await auditor.access_denied(AuditActor.user(email), path=request.url.path, code=exc.code)
        raise
    await db.commit()
    if outcome.change_link is not None:
        link = outcome.change_link
        return APIResponse(
            success=True,
            data=SignInResult(
                change_password_token=link.token, change_password_expires_at=link.expires_at
            ),
        )
    raw, row = await _password_session(sessions, outcome.person, request, response)
    await auditor.signed_in(AuditActor.user(row.email), role=", ".join(row.roles))
    return APIResponse(success=True, data=SignInResult(session=_session_info(row, raw)))


@router.post("/confirm", response_model=APIResponse[SessionInfo])
async def confirm_password(
    body: PasswordConfirm,
    request: Request,
    db: Db,
    sessions: Sessions,
    auditor: Auditor,
    current_user: SignedIn,
) -> APIResponse[SessionInfo]:
    """ "Confirm it's you" with your password: a fresh sign-in for this session (BR-AUTH-06)."""
    _passwords_only()
    raw = request.cookies.get(SESSION_COOKIE)
    if raw is None:
        raise _no_session()
    try:
        await people.check_password(db, current_user.email, body.password)
    except AppError as exc:
        await db.commit()
        await auditor.access_denied(
            AuditActor.user(current_user.email), path=request.url.path, code=exc.code
        )
        raise
    await db.commit()
    row = await sessions.step_up(raw)
    if row is None:
        raise _no_session()
    await auditor.stepped_up(AuditActor.user(current_user.email))
    return APIResponse(success=True, data=_session_info(row, raw))


@router.post("/password", response_model=APIResponse[SessionInfo])
async def change_password(
    body: PasswordChange,
    request: Request,
    response: Response,
    db: Db,
    sessions: Sessions,
    current_user: SignedIn,
) -> APIResponse[SessionInfo]:
    """Change your own password. Your other sessions end; this one starts afresh."""
    _passwords_only()
    person = await people.change_own_password(
        db, current_user.email, body.current_password, body.new_password
    )
    await db.commit()
    await sessions.revoke_all(person.email, "password_changed")
    raw, row = await _password_session(sessions, person, request, response)
    return APIResponse(success=True, data=_session_info(row, raw))


@router.get(
    "/password-link/{token}",
    response_model=APIResponse[PasswordLinkRead],
    dependencies=[Depends(throttled("link"))],
)
async def read_password_link(
    token: Annotated[str, Path(min_length=16, max_length=128)], db: Db
) -> APIResponse[PasswordLinkRead]:
    """Who a one-time link is for, so the console can greet them. Public: it's the link."""
    _passwords_only()
    link, person = await people.open_link(db, token)
    # Read before the rollback, which expires both rows.
    found = PasswordLinkRead(
        email=person.email,
        name=person.name,
        purpose=link.purpose,  # type: ignore[arg-type]  # checked by the table
        expires_at=link.expires_at,
    )
    await db.rollback()
    return APIResponse(success=True, data=found)


@router.post(
    "/password-link",
    response_model=APIResponse[PasswordLinkRead],
    dependencies=[Depends(throttled("link"))],
)
async def use_password_link(
    body: PasswordFromLink, db: Db, sessions: Sessions
) -> APIResponse[PasswordLinkRead]:
    """Choose a password with a one-time link; then sign in with it. Any session the person
    had ends."""
    _passwords_only()
    link, person = await people.open_link(db, body.token)
    purpose, expires_at = link.purpose, link.expires_at
    person = await people.use_link(db, body.token, body.new_password)
    await db.commit()
    await sessions.revoke_all(person.email, "password_set")
    return APIResponse(
        success=True,
        data=PasswordLinkRead(
            email=person.email,
            name=person.name,
            purpose=purpose,  # type: ignore[arg-type]  # checked by the table
            expires_at=expires_at,
        ),
    )


# --- Signing in with Microsoft Entra ID ---


def _entra_only() -> None:
    if "microsoft" not in settings.sign_in_methods:
        raise _not_found()


def _redirect_to_entra(entra: EntraClient, return_to: str | None, *, step_up: bool) -> Response:
    state = new_sign_in_state(return_to, step_up=step_up)
    response = RedirectResponse(entra.authorize_url(state), status_code=status.HTTP_302_FOUND)
    response.set_cookie(
        STATE_COOKIE,
        encode_state(state),
        max_age=STATE_LIFETIME_SECONDS,
        **cookie_settings(),  # type: ignore[arg-type]
    )
    return response


@router.get("/login")
async def entra_login(entra: Entra, return_to: str | None = Query(default=None)) -> Response:
    """Start signing in with Entra (authorisation code with PKCE)."""
    _entra_only()
    return _redirect_to_entra(entra, return_to, step_up=False)


@router.get("/step-up")
async def entra_step_up(entra: Entra, return_to: str | None = Query(default=None)) -> Response:
    """Sign in with Entra again now, for a sensitive command (BR-AUTH-06)."""
    _entra_only()
    return _redirect_to_entra(entra, return_to, step_up=True)


@router.get("/callback")
async def entra_callback(
    request: Request,
    entra: Entra,
    directory: Directory,
    db: Db,
    sessions: Sessions,
    auditor: Auditor,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
) -> Response:
    """Where Entra sends the browser back. Lets in someone an Admin added, with their roles,
    and returns to the console."""
    _entra_only()
    try:
        if error:
            raise SignInError("ENTRA_ERROR", f"Entra did not sign you in: {error}")
        sign_in = decode_state(request.cookies.get(STATE_COOKIE), state)
        if not code:
            raise SignInError("NO_CODE", "Entra returned no authorisation code")
        identity = await entra.sign_in(code, sign_in)
        try:
            person = await people.check_microsoft(db, identity.email)
        except AppError as exc:
            raise SignInError(exc.code, exc.message) from exc
        await db.commit()
    except SignInError as exc:
        await auditor.access_denied(ANONYMOUS, path=request.url.path, code=exc.code)
        failed = RedirectResponse(
            f"/?signin_error={exc.code}", status_code=status.HTTP_303_SEE_OTHER
        )
        failed.delete_cookie(STATE_COOKIE, **cookie_settings())  # type: ignore[arg-type]
        return failed

    # The account card's details; Graph failing leaves them out and never stops the sign-in.
    profile, photo = (
        await directory.read(identity.graph_token) if identity.graph_token else (None, None)
    )
    raw, _ = await sessions.create(
        provider="entra",
        subject=identity.subject,
        email=person.email,
        name=person.name or identity.name,
        roles=list(person.roles),
        auth_time=datetime.fromtimestamp(identity.auth_time, UTC),
        replaces=request.cookies.get(SESSION_COOKIE),
        profile=profile.to_dict() if profile else None,
        photo=photo,
    )
    actor = AuditActor.user(person.email)
    if sign_in.step_up:
        await auditor.stepped_up(actor)
    else:
        await auditor.signed_in(actor, role=", ".join(person.roles))
    response = RedirectResponse(sign_in.return_to, status_code=status.HTTP_303_SEE_OTHER)
    _set_session_cookie(response, raw)
    response.delete_cookie(STATE_COOKIE, **cookie_settings())  # type: ignore[arg-type]
    return response


@router.post("/microsoft/start", response_model=APIResponse[MicrosoftStart])
async def microsoft_start(response: Response, sessions: Sessions) -> APIResponse[MicrosoftStart]:
    """Before the browser goes to Entra: a fresh one-time nonce, kept here and tied to this
    browser by a short-lived signed cookie, so the ID token can only be used from here."""
    _entra_only()
    nonce, cookie = await sso_nonce.start(sessions.redis)
    response.set_cookie(
        sso_nonce.SSO_COOKIE,
        cookie,
        max_age=sso_nonce.SSO_LIFETIME_SECONDS,
        **cookie_settings(),  # type: ignore[arg-type]
    )
    return APIResponse(success=True, data=MicrosoftStart(nonce=nonce))


@router.post("/microsoft", response_model=APIResponse[SessionInfo])
async def microsoft_sign_in(
    body: MicrosoftSignIn,
    request: Request,
    response: Response,
    entra: Entra,
    directory: Directory,
    db: Db,
    sessions: Sessions,
    auditor: Auditor,
) -> APIResponse[SessionInfo]:
    """Sign in with the ID token the console's browser got from Entra (authorisation code with
    PKCE, in the browser, as a single-page app). The token must be this tenant's, for this app
    and this sign-in; then it lets in someone an Admin added, with their roles."""
    _entra_only()
    try:
        nonce = await sso_nonce.take_nonce(
            sessions.redis, request.cookies.get(sso_nonce.SSO_COOKIE)
        )

        async def fresh_and_unused(claims: dict[str, Any]) -> None:
            sso_nonce.check_fresh(claims)
            await sso_nonce.mark_used(sessions.redis, body.id_token, claims)

        identity = await entra.identity_from_id_token(
            body.id_token,
            nonce=nonce,
            access_token=body.access_token,
            on_claims=fresh_and_unused,
        )
        try:
            person = await people.check_microsoft(db, identity.email)
        except AppError as exc:
            raise SignInError(exc.code, exc.message) from exc
        await db.commit()
    except SignInError as exc:
        await auditor.access_denied(ANONYMOUS, path=request.url.path, code=exc.code)
        denied = AppError(status_code=status.HTTP_403_FORBIDDEN, code=exc.code, message=str(exc))
        raise denied from exc
    response.delete_cookie(sso_nonce.SSO_COOKIE, **cookie_settings())  # type: ignore[arg-type]
    profile, photo = (
        await directory.read(identity.graph_token) if identity.graph_token else (None, None)
    )
    raw, row = await sessions.create(
        provider="entra",
        subject=identity.subject,
        email=person.email,
        name=person.name or identity.name,
        roles=list(person.roles),
        auth_time=datetime.fromtimestamp(identity.auth_time, UTC),
        replaces=request.cookies.get(SESSION_COOKIE),
        profile=profile.to_dict() if profile else None,
        photo=photo,
    )
    actor = AuditActor.user(person.email)
    if body.step_up:
        await auditor.stepped_up(actor)
    else:
        await auditor.signed_in(actor, role=", ".join(person.roles))
    _set_session_cookie(response, raw)
    return APIResponse(success=True, data=_session_info(row, raw))


# --- Either way ---


@router.get("/me", response_model=APIResponse[CurrentUser])
async def get_my_profile(current_user: SignedIn) -> APIResponse[CurrentUser]:
    """Return identity and roles for the currently authenticated user."""
    return APIResponse(success=True, data=current_user)


@router.get("/session", response_model=APIResponse[SessionInfo])
async def get_session(
    request: Request, sessions: Sessions, current_user: SignedIn
) -> APIResponse[SessionInfo]:
    """The console's session: who, which roles, when it expires and its CSRF token."""
    raw = request.cookies.get(SESSION_COOKIE)
    resolved = await sessions.resolve(raw, slide=False) if raw else None
    if raw is None or resolved is None or resolved.session is None or resolved.problem:
        raise _no_session()
    return APIResponse(success=True, data=_session_info(resolved.session, raw))


def _profile_not_found() -> AppError:
    return AppError(
        status_code=status.HTTP_404_NOT_FOUND,
        code="PROFILE_NOT_FOUND",
        message="No directory profile for this sign-in",
    )


@router.get("/profile", response_model=APIResponse[DirectoryProfileRead])
async def get_directory_profile(
    request: Request, sessions: Sessions, current_user: SignedIn
) -> APIResponse[DirectoryProfileRead]:
    """The signed-in person's directory profile, read from Microsoft at sign-in and kept in
    their session. 404 for a password sign-in, or when the directory couldn't be read."""
    raw = request.cookies.get(SESSION_COOKIE)
    resolved = await sessions.resolve(raw, slide=False) if raw else None
    if resolved is None or resolved.session is None or resolved.problem:
        raise _profile_not_found()
    profile = resolved.session.profile
    if not profile:
        raise _profile_not_found()
    has_photo = await sessions.photo(raw) is not None if raw else False
    return APIResponse(
        success=True, data=DirectoryProfileRead.model_validate({**profile, "has_photo": has_photo})
    )


@router.get("/photo", response_model=None)
async def get_directory_photo(
    request: Request, sessions: Sessions, current_user: SignedIn
) -> Response:
    """The signed-in person's directory photo, or 404."""
    raw = request.cookies.get(SESSION_COOKIE)
    photo = await sessions.photo(raw) if raw else None
    if photo is None:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="PHOTO_NOT_FOUND",
            message="No directory photo for this sign-in",
        )
    return Response(
        content=photo.data,
        media_type=photo.content_type,
        headers={"Cache-Control": "private, max-age=3600"},
    )


@router.post("/logout", response_model=APIResponse[LogoutResult])
async def logout(
    request: Request,
    response: Response,
    sessions: Sessions,
    auditor: Auditor,
    entra: Entra,
    current_user: SignedIn,
) -> APIResponse[LogoutResult]:
    """End the session and record the sign-out (BR-AUTH-08). After a Microsoft sign-in, the
    console then sends the browser to `logout_url` to sign out of Entra as well."""
    raw = request.cookies.get(SESSION_COOKIE)
    via_entra = False
    if raw:
        resolved = await sessions.resolve(raw, slide=False)
        via_entra = resolved.session is not None and resolved.session.provider == "entra"
        await sessions.revoke(raw, "signed_out")
        response.delete_cookie(SESSION_COOKIE, **cookie_settings())  # type: ignore[arg-type]
    await auditor.signed_out(AuditActor.user(current_user.email))
    return APIResponse(
        success=True, data=LogoutResult(logout_url=entra.logout_url() if via_entra else None)
    )
