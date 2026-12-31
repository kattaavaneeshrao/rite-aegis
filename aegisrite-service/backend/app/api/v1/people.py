"""People, under Admin in the console (story A-02): who may sign in to Aegis, and with which roles.

An Admin adds a person and hands them the one-time link Aegis gives back, to choose their own
password; changes their name or roles, turns them off, or gives them a new link to reset their
password. Each change needs a recent sign-in and a reason, is written to the audit ledger, and
ends the person's sessions so it applies at once. Passwords are never shown or returned.
"""

import uuid
from dataclasses import asdict
from functools import lru_cache
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Sessions, get_current_user, get_db, require_any_role
from app.core.errors import HTTP_422, AppError
from app.models.person import Person
from app.schemas.audit import AuditActor
from app.schemas.auth import CurrentUser
from app.schemas.common import APIResponse
from app.schemas.people import (
    DirectoryPersonRead,
    LinkRead,
    PasswordReset,
    PersonAdded,
    PersonCreate,
    PersonRead,
    PersonUpdate,
    ResetRequest,
)
from app.services import people
from app.services.directory import AppDirectory, DirectoryUnavailableError
from app.services.people import IssuedLink

router = APIRouter(prefix="/people", tags=["people"], dependencies=[Depends(get_current_user)])


@lru_cache(maxsize=1)
def get_app_directory() -> AppDirectory:
    """The company directory, read with the app's own Entra sign-in; tests replace it."""
    return AppDirectory.from_settings()


Directory = Annotated[AppDirectory, Depends(get_app_directory)]
Session = Annotated[AsyncSession, Depends(get_db)]
Admin = Annotated[CurrentUser, Depends(require_any_role("Admin"))]
FreshAdmin = Annotated[CurrentUser, Depends(require_any_role("Admin", fresh=True))]
PersonId = Annotated[uuid.UUID, Path()]


def _read(person: Person) -> PersonRead:
    return PersonRead(
        id=person.id,
        email=person.email,
        name=person.name,
        roles=list(person.roles),
        active=person.active,
        has_password=bool(person.password_hash),
        must_change_password=person.must_change_password,
        locked_until=person.locked_until,
        last_sign_in_at=person.last_sign_in_at,
        created_by=person.created_by,
        created_at=person.created_at,
        updated_by=person.updated_by,
        updated_at=person.updated_at,
    )


def _link(link: IssuedLink) -> LinkRead:
    return LinkRead(token=link.token, purpose=link.purpose, expires_at=link.expires_at)


@router.get("", response_model=APIResponse[list[PersonRead]])
async def list_people(session: Session, user: Admin) -> APIResponse[list[PersonRead]]:
    """Everyone who may sign in, or could and was turned off."""
    return APIResponse(success=True, data=[_read(p) for p in await people.list_people(session)])


class DirectoryAnswer(BaseModel):
    enabled: bool
    people: list[DirectoryPersonRead]


def _unavailable(exc: DirectoryUnavailableError) -> AppError:
    return AppError(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        code="DIRECTORY_UNAVAILABLE",
        message=f"{exc}. Try again, or ask whoever runs Aegis.",
    )


@router.get("/directory", response_model=APIResponse[DirectoryAnswer])
async def search_directory(
    directory: Directory, user: Admin, q: Annotated[str, Query(max_length=64)] = ""
) -> APIResponse[DirectoryAnswer]:
    """Who in the company directory matches what an Admin typed (two letters or more), for
    adding them. `enabled` is false when Aegis has no directory to read, and then an address is
    typed in by hand."""
    if not directory.configured:
        return APIResponse(success=True, data=DirectoryAnswer(enabled=False, people=[]))
    found: list[DirectoryPersonRead] = []
    if len(q.strip()) >= 2:
        try:
            found = [DirectoryPersonRead(**asdict(u)) for u in await directory.search(q)]
        except DirectoryUnavailableError as exc:
            raise _unavailable(exc) from exc
    return APIResponse(success=True, data=DirectoryAnswer(enabled=True, people=found))


@router.post("", response_model=APIResponse[PersonAdded], status_code=status.HTTP_201_CREATED)
async def add_person(
    body: PersonCreate, session: Session, directory: Directory, user: FreshAdmin
) -> APIResponse[PersonAdded]:
    """Add someone, with their roles. With a company directory to read, they must be in it, and
    their name and address are the directory's. With password sign-in on, the answer carries
    their one-time welcome link, shown once."""
    email, name = body.email, body.name
    if directory.configured:
        try:
            found = await directory.lookup(body.email)
        except DirectoryUnavailableError as exc:
            raise _unavailable(exc) from exc
        if found is None:
            raise AppError(
                status_code=HTTP_422,
                code="NOT_IN_DIRECTORY",
                message=f"{body.email.strip().lower()} isn't in the company directory",
            )
        email, name = found.email, found.name
    person, link = await people.add_person(
        session,
        email=email,
        name=name,
        roles=list(body.roles),
        actor=AuditActor.user(user.email),
        reason=body.reason,
    )
    await session.commit()
    return APIResponse(
        success=True, data=PersonAdded(person=_read(person), link=_link(link) if link else None)
    )


@router.patch("/{person_id}", response_model=APIResponse[PersonRead])
async def change_person(
    person_id: PersonId, body: PersonUpdate, session: Session, sessions: Sessions, user: FreshAdmin
) -> APIResponse[PersonRead]:
    """Change someone's name or roles, or turn them off or on. Their sessions end, so they
    sign in again with what changed."""
    person = await people.change_person(
        session,
        person_id,
        name=body.name,
        roles=list(body.roles) if body.roles is not None else None,
        active=body.active,
        actor=AuditActor.user(user.email),
        reason=body.reason,
    )
    await session.commit()
    await sessions.revoke_all(person.email, "changed_by_admin")
    return APIResponse(success=True, data=_read(person))


@router.post("/{person_id}:reset-password", response_model=APIResponse[PasswordReset])
async def reset_password(
    person_id: PersonId,
    body: ResetRequest,
    session: Session,
    sessions: Sessions,
    user: FreshAdmin,
) -> APIResponse[PasswordReset]:
    """Give someone a new one-time link to choose a password. Their old password stops
    working and their sessions end."""
    person, link = await people.reset_password(
        session, person_id, actor=AuditActor.user(user.email), reason=body.reason
    )
    await session.commit()
    await sessions.revoke_all(person.email, "password_reset")
    return APIResponse(success=True, data=PasswordReset(person=_read(person), link=_link(link)))
