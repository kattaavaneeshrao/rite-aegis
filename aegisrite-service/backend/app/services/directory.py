"""The signed-in person's directory profile and photo, from Microsoft Graph (console plan C1).

Read once, during the Entra callback, with the access token from the code exchange
(delegated `User.Read`), and kept in the person's Redis session (services/sessions.py). The
console's account card shows them; nothing else uses them and they never decide access.

Graph failing never fails a sign-in: the person just has no profile, or no manager or photo.
"""

import logging
import time
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import quote

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)

GRAPH = "https://graph.microsoft.com/v1.0"
TIMEOUT_SECONDS = 5
# A 96x96 photo is a few kilobytes; anything far larger is not what was asked for.
PHOTO_MAX_BYTES = 100_000
PHOTO_TYPES = frozenset({"image/jpeg", "image/png", "image/gif"})
ME_FIELDS = (
    "displayName,mail,userPrincipalName,jobTitle,department,officeLocation,city,country,"
    "companyName,mobilePhone,businessPhones,employeeId"
)


@dataclass(frozen=True)
class Manager:
    name: str
    email: str | None


@dataclass(frozen=True)
class DirectoryProfile:
    name: str
    email: str
    job_title: str | None
    department: str | None
    office_location: str | None
    city: str | None
    country: str | None
    company: str | None
    mobile_phone: str | None
    business_phone: str | None
    employee_id: str | None
    manager: Manager | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DirectoryProfile":
        manager = data.get("manager")
        return cls(
            **{key: data.get(key) for key in _TEXT_FIELDS},
            name=str(data.get("name") or ""),
            email=str(data.get("email") or ""),
            manager=Manager(str(manager.get("name") or ""), manager.get("email"))
            if isinstance(manager, dict)
            else None,
        )


_TEXT_FIELDS = (
    "job_title",
    "department",
    "office_location",
    "city",
    "country",
    "company",
    "mobile_phone",
    "business_phone",
    "employee_id",
)


@dataclass(frozen=True)
class Photo:
    content_type: str
    data: bytes


def _text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    return value.strip()[:200] or None


def profile_from_graph(me: dict[str, Any], manager: dict[str, Any] | None) -> DirectoryProfile:
    phones = me.get("businessPhones")
    return DirectoryProfile(
        name=_text(me.get("displayName")) or "",
        email=(_text(me.get("mail")) or _text(me.get("userPrincipalName")) or "").lower(),
        job_title=_text(me.get("jobTitle")),
        department=_text(me.get("department")),
        office_location=_text(me.get("officeLocation")),
        city=_text(me.get("city")),
        country=_text(me.get("country")),
        company=_text(me.get("companyName")),
        mobile_phone=_text(me.get("mobilePhone")),
        business_phone=_text(phones[0]) if isinstance(phones, list) and phones else None,
        employee_id=_text(me.get("employeeId")),
        manager=Manager(_text(manager.get("displayName")) or "", _text(manager.get("mail")))
        if manager
        else None,
    )


class DirectoryClient:
    """Reads one person's profile, manager and photo from Graph."""

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport

    async def read(self, token: str) -> tuple[DirectoryProfile | None, Photo | None]:
        headers = {"Authorization": f"Bearer {token}"}
        try:
            async with httpx.AsyncClient(
                timeout=TIMEOUT_SECONDS, transport=self._transport, headers=headers
            ) as client:
                me = await client.get(f"{GRAPH}/me", params={"$select": ME_FIELDS})
                if me.status_code != 200:
                    logger.warning("Graph /me answered %s; no directory profile", me.status_code)
                    return None, None
                manager = await self._manager(client)
                photo = await self._photo(client)
                return profile_from_graph(me.json(), manager), photo
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Graph could not be read (%s); no directory profile", type(exc).__name__)
            return None, None

    async def _manager(self, client: httpx.AsyncClient) -> dict[str, Any] | None:
        # 404 when the person has no manager in the directory.
        response = await client.get(f"{GRAPH}/me/manager", params={"$select": "displayName,mail"})
        if response.status_code != 200:
            return None
        body = response.json()
        return body if isinstance(body, dict) else None

    async def _photo(self, client: httpx.AsyncClient) -> Photo | None:
        # 404 when the person has no photo.
        response = await client.get(f"{GRAPH}/me/photos/96x96/$value")
        content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
        if (
            response.status_code != 200
            or content_type not in PHOTO_TYPES
            or not 0 < len(response.content) <= PHOTO_MAX_BYTES
        ):
            return None
        return Photo(content_type=content_type, data=response.content)


# --- The company directory, for People (who an Admin may add) ---

AUTHORITY = "https://login.microsoftonline.com"
USER_FIELDS = "displayName,mail,userPrincipalName,jobTitle,department,accountEnabled"
SEARCH_LIMIT = 15


class DirectoryUnavailableError(Exception):
    """The directory could not be read: not set up, or Entra or Graph did not answer."""


@dataclass(frozen=True)
class DirectoryUser:
    name: str
    email: str
    job_title: str | None
    department: str | None


def user_from_graph(item: dict[str, Any]) -> DirectoryUser | None:
    email = (_text(item.get("mail")) or _text(item.get("userPrincipalName")) or "").lower()
    if not email or item.get("accountEnabled") is False:
        return None
    return DirectoryUser(
        name=_text(item.get("displayName")) or email,
        email=email,
        job_title=_text(item.get("jobTitle")),
        department=_text(item.get("department")),
    )


def _odata(value: str) -> str:
    """A string inside an OData filter: single quotes doubled."""
    return value.replace("'", "''")


class AppDirectory:
    """Finds the company's people in Microsoft Graph with the app's own sign-in (client
    credentials, application permission User.Read.All), so an Admin adds someone who is really
    in the directory, with their real name and address. The same Entra app that signs people in."""

    def __init__(
        self,
        *,
        tenant_id: str,
        client_id: str,
        client_secret: str,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.tenant_id = tenant_id
        self.client_id = client_id
        self.client_secret = client_secret
        self._transport = transport
        self._token: tuple[str, float] | None = None

    @classmethod
    def from_settings(cls) -> "AppDirectory":
        return cls(
            tenant_id=settings.entra_tenant_id,
            client_id=settings.entra_client_id,
            client_secret=settings.entra_client_secret,
        )

    @property
    def configured(self) -> bool:
        return bool(
            self.tenant_id.strip() and self.client_id.strip() and self.client_secret.strip()
        )

    async def _app_token(self, client: httpx.AsyncClient) -> str:
        if self._token and self._token[1] > time.monotonic():
            return self._token[0]
        response = await client.post(
            f"{AUTHORITY}/{self.tenant_id}/oauth2/v2.0/token",
            data={
                "grant_type": "client_credentials",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "scope": "https://graph.microsoft.com/.default",
            },
        )
        body = response.json() if response.content else {}
        token = body.get("access_token") if isinstance(body, dict) else None
        if response.status_code != 200 or not isinstance(token, str):
            raise DirectoryUnavailableError("Entra did not give the app a token")
        lifetime = int(body.get("expires_in") or 300)
        self._token = (token, time.monotonic() + max(lifetime - 60, 30))
        return token

    async def _get(self, path: str, params: dict[str, str]) -> httpx.Response:
        if not self.configured:
            raise DirectoryUnavailableError("The company directory is not set up")
        try:
            async with httpx.AsyncClient(
                timeout=TIMEOUT_SECONDS, transport=self._transport
            ) as client:
                token = await self._app_token(client)
                response = await client.get(
                    f"{GRAPH}{path}", params=params, headers={"Authorization": f"Bearer {token}"}
                )
        except (httpx.HTTPError, ValueError) as exc:
            raise DirectoryUnavailableError("The company directory could not be reached") from exc
        if response.status_code in (401, 403):
            self._token = None
            raise DirectoryUnavailableError("The app may not read the company directory")
        return response

    async def search(self, text: str) -> list[DirectoryUser]:
        """Enabled members whose name or address starts with the text."""
        q = _odata(text.strip())
        if not q:
            return []
        response = await self._get(
            "/users",
            {
                "$select": USER_FIELDS,
                "$top": str(SEARCH_LIMIT),
                "$filter": (
                    "accountEnabled eq true and userType eq 'Member' and "
                    f"(startswith(displayName,'{q}') or startswith(mail,'{q}') "
                    f"or startswith(userPrincipalName,'{q}'))"
                ),
            },
        )
        if response.status_code != 200:
            raise DirectoryUnavailableError(f"Graph answered {response.status_code}")
        found = response.json().get("value", [])
        users = [u for u in (user_from_graph(i) for i in found if isinstance(i, dict)) if u]
        return sorted(users, key=lambda u: u.name.lower())

    async def lookup(self, email: str) -> DirectoryUser | None:
        """The person with this address, or None when the directory has nobody enabled by it."""
        address = quote(email.strip().lower(), safe="@")
        response = await self._get(f"/users/{address}", {"$select": USER_FIELDS})
        if response.status_code in (400, 404):
            return None
        if response.status_code != 200:
            raise DirectoryUnavailableError(f"Graph answered {response.status_code}")
        body = response.json()
        return user_from_graph(body) if isinstance(body, dict) else None
