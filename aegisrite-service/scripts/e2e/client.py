# ruff: noqa: T201
"""HTTP client and helpers for the Aegis v2 end-to-end scenarios.

Every path, header and field name here was checked against the backend code
(`backend/app/api/v1/*.py` and `backend/app/schemas/*.py`):

- Sign in: `POST /api/v1/auth/login` with `{"email", "password"}`. The answer is
  `{"success": true, "data": {"session": {..., "csrf_token": "..."}}}` and the session cookie
  `__Host-aegis_session` is set on the response.
- Every request that changes something must send the token as the `X-CSRF-Token` header.
- The session cookie is `Secure`. A browser still sends it to `http://localhost`, but Python's
  cookie jar does not, so `login()` copies it into a plain cookie when the console is plain http.
- Detection intake is `POST /api/v1/incidents/events` (Admin or Operator). It answers 202 with
  `{event_id, workflow_id, grouping_key}`: there is no incident id in the answer, so
  `find_incident()` looks the incident up afterwards.
"""

import json
import os
import sys
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, cast

import httpx

DEFAULT_PRODUCT = "RITESYNC"
DEFAULT_ENVIRONMENT = "LOCAL_STACK"  # override with AEGIS_ENVIRONMENT


class ApiError(RuntimeError):
    """The API answered with an error; keeps the status and Aegis's error code."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(f"HTTP {status} {code}: {message}")
        self.status = status
        self.code = code


class AegisClient:
    """HTTP client for the Aegis REST API (signed in with a password)."""

    def __init__(
        self,
        base_url: str | None = None,
        email: str | None = None,
        password: str | None = None,
        *,
        email_var: str = "AEGIS_ADMIN_USER",
        password_var: str = "AEGIS_ADMIN_PASSWORD",
    ) -> None:
        """Read the settings from the environment when they are not passed.

        - AEGIS_URL: the service, default http://localhost:8000
        - AEGIS_ADMIN_USER: sign-in email, default admin@aegis.local
        - AEGIS_ADMIN_PASSWORD: required; the script exits when it is missing
        - AEGIS_PRODUCT / AEGIS_ENVIRONMENT: what to test against, default RITESYNC / LOCAL_STACK
        """
        raw_url = base_url or os.environ.get("AEGIS_URL", "http://localhost:8000")
        self.base_url = raw_url.rstrip("/")
        self.email = email or os.environ.get(email_var, "admin@aegis.local")
        resolved = password or os.environ.get(password_var)
        if not resolved:
            sys.exit(f"Error: {password_var} is required for live runs. Set it first.")
        self._password = resolved
        self.product = os.environ.get("AEGIS_PRODUCT", DEFAULT_PRODUCT)
        self.environment = os.environ.get("AEGIS_ENVIRONMENT", DEFAULT_ENVIRONMENT)
        self.csrf_token: str | None = None
        # uvicorn closes an idle connection after 5 seconds; letting ours expire sooner stops a
        # request from landing on a connection the server already dropped.
        self.http = httpx.Client(
            base_url=self.base_url,
            timeout=90.0,
            limits=httpx.Limits(keepalive_expiry=2.0),
        )

    def __enter__(self) -> "AegisClient":
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def close(self) -> None:
        """Close the HTTP connections."""
        self.http.close()

    def login(self) -> dict[str, Any]:
        """Sign in and keep the session cookie and the CSRF token. Returns the session info."""
        resp = self.http.post(
            "/api/v1/auth/login", json={"email": self.email, "password": self._password}
        )
        body = self._unwrap(resp, (200,))
        session = body.get("session") if isinstance(body, dict) else None
        if not isinstance(session, dict):
            raise RuntimeError(
                "Sign-in gave no session (a password someone else set returns a one-time "
                "link to choose a new one instead; change it in the console first)."
            )
        info = cast(dict[str, Any], session)
        token = info.get("csrf_token")
        if not isinstance(token, str) or not token:
            raise RuntimeError("Sign-in succeeded but the session had no csrf_token")
        self.csrf_token = token
        if self.base_url.startswith("http://"):
            # The cookie is Secure; the cookie jar would not send it over plain http.
            for cookie in list(self.http.cookies.jar):
                self.http.cookies.set(cookie.name, cookie.value or "")
        return info

    def request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        """Send a request; changing requests carry the CSRF header."""
        headers = dict(kwargs.pop("headers", {}))
        if method.upper() not in ("GET", "HEAD", "OPTIONS") and self.csrf_token:
            headers.setdefault("X-CSRF-Token", self.csrf_token)
        try:
            return self.http.request(method, path, headers=headers, **kwargs)
        except httpx.RemoteProtocolError:
            if method.upper() not in ("GET", "HEAD", "OPTIONS"):
                raise
            return self.http.request(method, path, headers=headers, **kwargs)

    def get(self, path: str, **kwargs: Any) -> httpx.Response:
        """GET with the session."""
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs: Any) -> httpx.Response:
        """POST with the session and the CSRF header."""
        return self.request("POST", path, **kwargs)

    @staticmethod
    def _unwrap(resp: httpx.Response, ok: tuple[int, ...]) -> Any:
        """The `data` of an `{success, data, error}` answer, or an ApiError."""
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if resp.status_code not in ok:
            error = body.get("error") if isinstance(body, dict) else None
            error = error if isinstance(error, dict) else {}
            raise ApiError(
                resp.status_code,
                str(error.get("code", "UNKNOWN")),
                str(error.get("message", resp.text[:200])),
            )
        return body.get("data") if isinstance(body, dict) else None

    def get_data(self, path: str, **params: Any) -> Any:
        """GET and return the answer's `data`."""
        return self._unwrap(self.get(path, params=params or None), (200,))

    def post_data(self, path: str, payload: dict[str, Any], ok: tuple[int, ...] = (200,)) -> Any:
        """POST a JSON body and return the answer's `data`."""
        return self._unwrap(self.post(path, json=payload), ok)

    # --- incidents -------------------------------------------------------------------------

    def list_incidents(self, **filters: Any) -> list[dict[str, Any]]:
        """Every incident matching the filters (pages of 200)."""
        rows: list[dict[str, Any]] = []
        offset = 0
        while True:
            page = self.get_data("/api/v1/incidents", limit=200, offset=offset, **filters)
            rows.extend(page)
            if len(page) < 200:
                return rows
            offset += 200

    def get_incident(self, incident_id: str) -> dict[str, Any]:
        """One incident. Its state is in the `status` field (OPEN, HELD, AWAITING_APPROVAL ...)."""
        return cast(dict[str, Any], self.get_data(f"/api/v1/incidents/{incident_id}"))

    def ingest_event(self, event: dict[str, Any]) -> dict[str, Any]:
        """Send a detection event: 202 with event_id, workflow_id and grouping_key."""
        return cast(dict[str, Any], self.post_data("/api/v1/incidents/events", event, ok=(202,)))

    def find_incident(
        self,
        rule_id: str,
        entity: str,
        timeout_s: int = 120,
        every_s: int = 3,
        since: datetime | None = None,
    ) -> dict[str, Any]:
        """The newest incident of this rule and entity, once the incident workflow created it.

        `since`: only an incident created after that moment (an earlier run's incident for the
        same entity is not the one just sent).
        """
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            rows = self.list_incidents(
                product=self.product,
                environment=self.environment,
                scope="environment",
                state="all",
                rule_id=rule_id,
            )
            rows = [r for r in rows if r.get("entity") == entity]
            if since is not None:
                rows = [
                    r
                    for r in rows
                    if datetime.fromisoformat(str(r["created_at"]).replace("Z", "+00:00")) >= since
                ]
            if rows:
                return max(rows, key=lambda r: str(r.get("created_at")))
            time.sleep(every_s)
        raise TimeoutError(f"No incident for {rule_id} on {entity} within {timeout_s} seconds")

    def wait_for(
        self,
        incident_id: str,
        condition: Callable[[dict[str, Any]], bool],
        timeout_s: int = 600,
        every_s: int = 10,
    ) -> dict[str, Any]:
        """Poll an incident until `condition` holds. Model calls take 40-60 seconds each."""
        start = time.time()
        print(f"Polling incident {incident_id} (timeout {timeout_s}s, every {every_s}s)...")
        while time.time() - start < timeout_s:
            incident = self.get_incident(incident_id)
            elapsed = time.time() - start
            status = incident.get("status", "unknown")
            if condition(incident):
                print(f"  condition met after {elapsed:.0f}s (status={status})")
                return incident
            print(f"  status={status} (elapsed {elapsed:.0f}s of {timeout_s}s)")
            time.sleep(every_s)
        raise TimeoutError(f"Incident {incident_id} did not reach the condition in {timeout_s}s")

    # --- Ask Aegis -------------------------------------------------------------------------

    def ask(self, question: str) -> list[dict[str, Any]]:
        """Ask the Assistant: `POST /api/v1/ask/stream` streams one JSON event per line.

        Events: `conversation`, then `tool` and `result` pairs, then `answer` (or `error`).
        """
        payload = {
            "question": question,
            "product": self.product,
            "environment": self.environment,
        }
        events: list[dict[str, Any]] = []
        headers = {"X-CSRF-Token": self.csrf_token or ""}
        with self.http.stream(
            "POST", "/api/v1/ask/stream", json=payload, headers=headers, timeout=180.0
        ) as resp:
            if resp.status_code != 200:
                resp.read()
                self._unwrap(resp, (200,))
            for line in resp.iter_lines():
                if line.strip():
                    events.append(json.loads(line))
        return events


def detection_event(
    scenario: str,
    *,
    rule_id: str,
    entity: str,
    summary: str,
    lines: list[str],
    product: str = DEFAULT_PRODUCT,
    environment: str = DEFAULT_ENVIRONMENT,
) -> dict[str, Any]:
    """A body for `POST /api/v1/incidents/events` (`DetectionEventIn`).

    `rule_id` is a catalog rule such as F01, or U01 for an anomaly no rule describes.
    The evidence lines are shown on the incident; `level` and `component` follow the shape of
    RiteSync's own log lines.
    """
    now = datetime.now(UTC).isoformat()
    return {
        "event_id": f"e2e-{scenario}-{uuid.uuid4().hex[:8]}",
        "rule_id": rule_id,
        "product": product,
        "environment": environment,
        "entity": entity,
        "summary": summary,
        "evidence": [
            {"time": now, "line": line, "level": "error", "component": "ritesync-loader"}
            for line in lines
        ],
    }
