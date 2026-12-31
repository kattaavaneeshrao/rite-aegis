import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

# BRD 2.3 roles (decision E7).
UserRole = Literal["Admin", "Operator", "OnCall", "SecOps", "CodeOwner"]
SignInMethod = Literal["password", "microsoft"]

# Who may do what (BRD 2.3 permission matrix, decision E7). Who approves is a setting,
# APPROVAL_ROLES (decision G29).
KILLSWITCH_ON_ROLES = ("Admin", "Operator", "OnCall", "SecOps")
KILLSWITCH_OFF_ROLES = ("Admin",)
PAUSE_ROLES = ("Admin", "Operator", "OnCall", "SecOps")
RESUME_ROLES = ("Admin",)

EMAIL_PATTERN = r"^[^@\s]+@[^@\s]+$"


class PasswordSignIn(BaseModel):
    """Signing in with an email and password (story A-02)."""

    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=254, pattern=EMAIL_PATTERN)
    password: str = Field(min_length=1, max_length=256)


class PasswordConfirm(BaseModel):
    """ "Confirm it's you" with a password (BR-AUTH-06)."""

    model_config = ConfigDict(extra="forbid")

    password: str = Field(min_length=1, max_length=256)


class PasswordChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=1, max_length=256)


class PasswordFromLink(BaseModel):
    """Choosing a password with a one-time link."""

    model_config = ConfigDict(extra="forbid")

    token: str = Field(min_length=16, max_length=128)
    new_password: str = Field(min_length=1, max_length=256)


class SignInResult(BaseModel):
    """What a password sign-in gave: a session, or a one-time link to choose a password first
    (a password someone else set, such as the first Admin's)."""

    session: "SessionInfo | None" = None
    change_password_token: str | None = None
    change_password_expires_at: datetime | None = None


class PasswordLinkRead(BaseModel):
    """Who a one-time link is for, before they choose their password."""

    email: str
    name: str
    purpose: Literal["welcome", "reset", "first_sign_in"]
    expires_at: datetime


class CurrentUser(BaseModel):
    email: str
    roles: list[str]
    name: str | None = None
    # The last full sign-in; sensitive commands need it to be recent (BR-AUTH-06).
    auth_time: datetime | None = None
    session_id: uuid.UUID | None = None
    # How they signed in: "password" or "entra" (Microsoft).
    provider: str | None = None

    def has_role(self, role: str) -> bool:
        return role in self.roles


class SessionInfo(BaseModel):
    """The signed-in person and their session, for the console (GET /auth/session)."""

    email: str
    name: str
    roles: list[str]
    provider: Literal["password", "entra"]
    auth_time: datetime
    idle_expires_at: datetime
    absolute_expires_at: datetime
    step_up_minutes: int
    # Whether their roles may approve or reject plans (APPROVAL_ROLES, decision G29).
    can_approve: bool = False
    # Send as X-CSRF-Token on every request that changes something.
    csrf_token: str


class MicrosoftConfig(BaseModel):
    """What the console's browser needs to start a Microsoft sign-in (public identifiers)."""

    tenant_id: str
    client_id: str


class AuthConfig(BaseModel):
    """How the console signs people in."""

    methods: list[SignInMethod]
    roles: list[str]
    password_min_length: int
    microsoft: MicrosoftConfig | None = None


class MicrosoftStart(BaseModel):
    """The one-time nonce for this browser's Microsoft sign-in (also tied to a cookie)."""

    nonce: str


class MicrosoftSignIn(BaseModel):
    """Entra's answer to the browser sign-in, for the backend to check and start a session.
    The nonce is not here: the backend kept it when the sign-in started."""

    model_config = ConfigDict(extra="forbid")

    id_token: str = Field(min_length=20, max_length=16_384)
    # Ignored: an older console sent its own nonce, which is what must not be trusted.
    nonce: str | None = Field(default=None, max_length=256)
    access_token: str | None = Field(default=None, max_length=16_384)
    step_up: bool = False


class ManagerRead(BaseModel):
    name: str
    email: str | None = None


class DirectoryProfileRead(BaseModel):
    """The signed-in person as the company directory describes them (GET /auth/profile).
    Shown on the console's account card; it never decides access."""

    name: str
    email: str
    job_title: str | None = None
    department: str | None = None
    office_location: str | None = None
    city: str | None = None
    country: str | None = None
    company: str | None = None
    mobile_phone: str | None = None
    business_phone: str | None = None
    employee_id: str | None = None
    manager: ManagerRead | None = None
    has_photo: bool = False


class LogoutResult(BaseModel):
    # Where to send the browser to finish signing out of Entra; none for a password sign-in.
    logout_url: str | None = None


SignInResult.model_rebuild()
