"""The people who may use Aegis and how they sign in (story A-02).

- An Admin adds each person with their roles. With password sign-in on, Aegis gives the Admin a
  one-time link for the person to choose their password; the Admin never sees one.
- An Admin can change a person's name and roles, turn them off, or give them a new link to
  reset their password. Each of these ends the person's sessions (the caller does, after the
  commit). The last active Admin can't be turned off or lose the role.
- Password sign-in checks the hash; wrong passwords in a row lock the account for a while.
  A person whose password was set by someone else (the seeded Admin) gets a one-time link
  instead of a session, to choose their own first.
- The first Admin comes from .env (ADMIN_EMAIL), added when no active Admin exists.

Every change is written to the audit ledger; tokens and passwords never are.
"""

import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache

from fastapi import status
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import ROLES, settings
from app.core.errors import HTTP_422, AppError
from app.models.person import PasswordLink, Person
from app.repositories.audit_repo import AuditRepository
from app.schemas.audit import AuditActor
from app.services.passwords import hash_password, password_problem, verify_password

SYSTEM = AuditActor.system("aegis")
# The seeded Admin's first sign-in gets this long to choose a password.
FIRST_SIGN_IN_MINUTES = 15


@dataclass(frozen=True)
class IssuedLink:
    """A one-time link's token, shown once to whoever hands it on."""

    token: str
    purpose: str
    expires_at: datetime


@dataclass(frozen=True)
class SignInOutcome:
    """A password sign-in: the person, or the link to choose a new password first."""

    person: Person
    change_link: IssuedLink | None = None


def _error(code: str, message: str, http: int = HTTP_422) -> AppError:
    return AppError(status_code=http, code=code, message=message)


def normal_email(email: str) -> str:
    return email.strip().lower()


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@lru_cache(maxsize=1)
def _decoy_hash() -> str:
    """Checked against when there is no account, so its absence takes as long to answer."""
    return hash_password(secrets.token_urlsafe(16))


def _roles(roles: list[str]) -> list[str]:
    unknown = sorted(set(roles) - set(ROLES))
    if unknown:
        raise _error("UNKNOWN_ROLE", f"Not a role: {', '.join(unknown)}")
    if not roles:
        raise _error("NO_ROLE", "Give them at least one role")
    return [role for role in ROLES if role in roles]


async def list_people(session: AsyncSession) -> list[Person]:
    return list((await session.execute(select(Person).order_by(Person.email))).scalars())


async def person_by_email(session: AsyncSession, email: str) -> Person | None:
    found: Person | None = await session.scalar(
        select(Person).where(Person.email == normal_email(email))
    )
    return found


async def _get(session: AsyncSession, person_id: uuid.UUID) -> Person:
    person = await session.get(Person, person_id, with_for_update=True)
    if person is None:
        raise _error("PERSON_NOT_FOUND", "There is no such person", status.HTTP_404_NOT_FOUND)
    return person


async def _active_admins(session: AsyncSession) -> int:
    count: int | None = await session.scalar(
        select(func.count())
        .select_from(Person)
        .where(Person.active.is_(True), Person.roles.contains(["Admin"]))
    )
    return count or 0


async def issue_link(
    session: AsyncSession, person: Person, purpose: str, *, by: AuditActor
) -> IssuedLink:
    """A new one-time link for `person`; any unused one they had stops working."""
    now = datetime.now(UTC)
    token = secrets.token_urlsafe(32)
    lifetime = (
        timedelta(minutes=FIRST_SIGN_IN_MINUTES)
        if purpose == "first_sign_in"
        else timedelta(hours=settings.password_link_hours)
    )
    await session.execute(
        delete(PasswordLink).where(
            PasswordLink.person_id == person.id, PasswordLink.used_at.is_(None)
        )
    )
    link = PasswordLink(
        id=uuid.uuid4(),
        person_id=person.id,
        token_hash=token_hash(token),
        purpose=purpose,
        created_by=by.name,
        created_at=now,
        expires_at=now + lifetime,
    )
    session.add(link)
    await session.flush()
    if purpose != "first_sign_in":
        await AuditRepository(session).append_block(
            "PASSWORD_LINK_ISSUED",
            {"email": person.email, "purpose": purpose, "expires_at": link.expires_at.isoformat()},
            actor=by,
            target_type="person",
            target_id=person.email,
            reason="A link to choose a password",
        )
    return IssuedLink(token, purpose, link.expires_at)


async def add_person(
    session: AsyncSession,
    *,
    email: str,
    name: str,
    roles: list[str],
    actor: AuditActor,
    reason: str,
) -> tuple[Person, IssuedLink | None]:
    """Add someone who may sign in. With password sign-in on, returns their welcome link.
    The caller commits."""
    address = normal_email(email)
    if await person_by_email(session, address) is not None:
        raise _error("PERSON_EXISTS", f"{address} is already here", status.HTTP_409_CONFLICT)
    now = datetime.now(UTC)
    person = Person(
        id=uuid.uuid4(),
        email=address,
        name=name.strip(),
        roles=_roles(roles),
        password_hash=None,
        must_change_password=False,
        active=True,
        failed_sign_ins=0,
        created_by=actor.name,
        created_at=now,
        updated_by=actor.name,
        updated_at=now,
    )
    session.add(person)
    await session.flush()
    await AuditRepository(session).append_block(
        "PERSON_ADDED",
        {"email": address, "name": person.name, "roles": person.roles},
        actor=actor,
        target_type="person",
        target_id=address,
        reason=reason,
    )
    link = (
        await issue_link(session, person, "welcome", by=actor)
        if "password" in settings.sign_in_methods
        else None
    )
    return person, link


async def change_person(
    session: AsyncSession,
    person_id: uuid.UUID,
    *,
    name: str | None,
    roles: list[str] | None,
    active: bool | None,
    actor: AuditActor,
    reason: str,
) -> Person:
    """Change a person's name, roles or whether they may sign in. The caller commits, then
    ends their sessions so the change applies at once."""
    person = await _get(session, person_id)
    new_name = name.strip() if name is not None else person.name
    new_roles = _roles(roles) if roles is not None else list(person.roles)
    new_active = active if active is not None else person.active
    before = {"name": person.name, "roles": list(person.roles), "active": person.active}
    after = {"name": new_name, "roles": new_roles, "active": new_active}
    if after == before:
        raise _error("NOTHING_TO_CHANGE", "Nothing to change")
    was_admin = person.active and "Admin" in person.roles
    stays_admin = new_active and "Admin" in new_roles
    if was_admin and not stays_admin and await _active_admins(session) <= 1:
        raise _error(
            "LAST_ADMIN",
            "This is the last active Admin; make someone else an Admin first",
            status.HTTP_409_CONFLICT,
        )
    if new_active and not person.active:
        person.failed_sign_ins, person.locked_until = 0, None
    person.name, person.roles, person.active = new_name, new_roles, new_active
    person.updated_by, person.updated_at = actor.name, datetime.now(UTC)
    await session.flush()
    changed = sorted(k for k in after if after[k] != before[k])
    await AuditRepository(session).append_block(
        "PERSON_CHANGED",
        {"email": person.email, "changed": changed, "before": before, "after": after},
        actor=actor,
        target_type="person",
        target_id=person.email,
        reason=reason,
    )
    return person


async def reset_password(
    session: AsyncSession, person_id: uuid.UUID, *, actor: AuditActor, reason: str
) -> tuple[Person, IssuedLink]:
    """A new link for the person to choose a password; the old password stops working at once.
    The caller commits, then ends their sessions."""
    if "password" not in settings.sign_in_methods:
        raise _error("PASSWORDS_OFF", "Signing in with a password is turned off")
    person = await _get(session, person_id)
    if not person.active:
        raise _error("PERSON_OFF", f"{person.email} is turned off; turn them on first")
    person.password_hash = None
    person.must_change_password = False
    person.failed_sign_ins, person.locked_until = 0, None
    person.updated_by, person.updated_at = actor.name, datetime.now(UTC)
    await AuditRepository(session).append_block(
        "PASSWORD_RESET",
        {"email": person.email},
        actor=actor,
        target_type="person",
        target_id=person.email,
        reason=reason,
    )
    return person, await issue_link(session, person, "reset", by=actor)


async def open_link(session: AsyncSession, token: str) -> tuple[PasswordLink, Person]:
    """The link a token belongs to, if it still works."""
    link = await session.scalar(
        select(PasswordLink).where(PasswordLink.token_hash == token_hash(token)).with_for_update()
    )
    person = await session.get(Person, link.person_id) if link is not None else None
    if (
        link is None
        or person is None
        or link.used_at is not None
        or link.expires_at <= datetime.now(UTC)
        or not person.active
    ):
        raise _error(
            "LINK_INVALID",
            "This link doesn't work any more; ask an Admin for a new one",
            status.HTTP_410_GONE,
        )
    return link, person


async def use_link(session: AsyncSession, token: str, password: str) -> Person:
    """Choose a password with a one-time link. The caller commits, then ends the person's
    sessions."""
    link, person = await open_link(session, token)
    problem = password_problem(password, email=person.email)
    if problem:
        raise _error("PASSWORD_WEAK", problem)
    if verify_password(password, person.password_hash):
        raise _error("PASSWORD_SAME", "Choose a password other than the one you had")
    now = datetime.now(UTC)
    link.used_at = now
    person.password_hash = hash_password(password)
    person.must_change_password = False
    person.failed_sign_ins, person.locked_until = 0, None
    person.password_changed_at, person.updated_at = now, now
    person.updated_by = person.email
    await AuditRepository(session).append_block(
        "PASSWORD_SET",
        {"email": person.email, "purpose": link.purpose},
        actor=AuditActor.user(person.email),
        target_type="person",
        target_id=person.email,
        reason="Chose a password with a one-time link",
    )
    return person


async def change_own_password(session: AsyncSession, email: str, current: str, new: str) -> Person:
    """A signed-in person changes their own password. The caller commits, then ends their
    other sessions."""
    person = await person_by_email(session, email)
    if person is None or not person.active:
        raise _error("PERSON_NOT_FOUND", "There is no such person", status.HTTP_404_NOT_FOUND)
    if not verify_password(current, person.password_hash):
        raise _error(
            "WRONG_PASSWORD", "Your current password isn't right", status.HTTP_403_FORBIDDEN
        )
    problem = password_problem(new, email=person.email)
    if problem:
        raise _error("PASSWORD_WEAK", problem)
    if current == new:
        raise _error("PASSWORD_SAME", "Choose a password other than the one you have")
    now = datetime.now(UTC)
    person.password_hash = hash_password(new)
    person.password_changed_at, person.updated_at, person.updated_by = now, now, person.email
    await AuditRepository(session).append_block(
        "PASSWORD_CHANGED",
        {"email": person.email},
        actor=AuditActor.user(person.email),
        target_type="person",
        target_id=person.email,
        reason="Changed their own password",
    )
    return person


async def check_password(session: AsyncSession, email: str, password: str) -> SignInOutcome:
    """Sign in with an email and password. Wrong ones count towards a lock. The caller commits
    whatever the result, so the count is kept."""
    if "password" not in settings.sign_in_methods:
        raise _error("PASSWORDS_OFF", "Signing in with a password is turned off")
    wrong = _error(
        "INVALID_CREDENTIALS", "That email and password don't match", status.HTTP_401_UNAUTHORIZED
    )
    person = await person_by_email(session, email)
    if person is None or not person.active or not person.password_hash:
        verify_password(password, _decoy_hash())
        raise wrong
    now = datetime.now(UTC)
    right = verify_password(password, person.password_hash)
    if person.locked_until is not None and person.locked_until > now:
        # Answered exactly like a wrong password (even the right one), so nobody can tell a
        # locked account from a wrong guess; the hash was checked all the same, for the timing.
        raise wrong
    if not right:
        person.failed_sign_ins += 1
        if person.failed_sign_ins >= settings.sign_in_max_failures:
            until = now + timedelta(minutes=settings.sign_in_lock_minutes)
            person.failed_sign_ins, person.locked_until = 0, until
            await AuditRepository(session).append_block(
                "ACCOUNT_LOCKED",
                {"email": person.email, "until": until.isoformat()},
                actor=SYSTEM,
                target_type="person",
                target_id=person.email,
                reason=f"{settings.sign_in_max_failures} wrong passwords in a row",
            )
        raise wrong
    person.failed_sign_ins, person.locked_until = 0, None
    if person.must_change_password:
        return SignInOutcome(person, await issue_link(session, person, "first_sign_in", by=SYSTEM))
    person.last_sign_in_at = now
    return SignInOutcome(person)


async def check_microsoft(session: AsyncSession, email: str) -> Person:
    """The person an Entra sign-in is for: someone an Admin added, still active."""
    person = await person_by_email(session, email)
    if person is None or not person.active:
        raise _error(
            "NOT_A_PERSON",
            f"{normal_email(email)} hasn't been added to Aegis; ask an Admin",
            status.HTTP_403_FORBIDDEN,
        )
    person.last_sign_in_at = datetime.now(UTC)
    return person


async def ensure_first_admin(session: AsyncSession) -> str | None:
    """With no active Admin, add (or bring back) ADMIN_EMAIL as one, with
    ADMIN_INITIAL_PASSWORD to be changed at the first sign-in. Returns what was done, or None.
    The caller commits."""
    if await _active_admins(session) > 0:
        return None
    now = datetime.now(UTC)
    address = normal_email(settings.admin_email)
    person = await person_by_email(session, address)
    if person is None:
        person = Person(
            id=uuid.uuid4(),
            email=address,
            name=settings.admin_name.strip(),
            roles=["Admin"],
            failed_sign_ins=0,
            active=True,
            created_by=SYSTEM.name,
            created_at=now,
        )
        session.add(person)
        done = "added"
    else:
        person.active = True
        person.roles = _roles([*person.roles, "Admin"])
        done = "restored"
    person.password_hash = hash_password(settings.admin_initial_password)
    person.must_change_password = True
    person.failed_sign_ins, person.locked_until = 0, None
    person.updated_by, person.updated_at = SYSTEM.name, now
    await session.flush()
    await AuditRepository(session).append_block(
        "PERSON_ADDED" if done == "added" else "PERSON_CHANGED",
        {"email": address, "roles": person.roles, "first_admin": True},
        actor=SYSTEM,
        target_type="person",
        target_id=address,
        reason="No active Admin: the first Admin from ADMIN_EMAIL",
    )
    return f"{address} {done} as the first Admin; they choose a password at their first sign-in"
