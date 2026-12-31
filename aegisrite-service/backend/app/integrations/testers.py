"""Test connection, per component type (system-map-design.md, sections 3 and 7).

Each test makes one small, fixed request: it never sends logs, incident data or anything of the
map's but the component's own settings. It resolves the host first and refuses one that points
somewhere Aegis must not connect (app.integrations.addresses), and gives up after
TEST_TIMEOUT_SECONDS. The answer is one plain sentence either way.

PostgreSQL, Oracle, MySQL and SQL Server databases are signed in to with their read-only user
(and timed, see `probe_database`), and Kafka's consumer group lag is read
(app.integrations.deep_checks, story M-10). What Aegis has no client for (Fabric, SFTP), or
a box without its user, or an engine whose driver can't be loaded, is tested by reaching its port,
and says so: the credentials are checked when Aegis first uses them. A Teams box is sent a test
card and an Email box with a To address a test message (app.notifications).
"""

import asyncio
import re
import ssl
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.ai.providers import provider_error
from app.integrations.addresses import check_resolved, check_url
from app.integrations.db_grants import unreadable_detail
from app.integrations.deep_checks import (
    DEEP_ENGINES,
    SAMPLE_ENGINES,
    DatabaseCheck,
    DatabaseLogin,
    DatabaseSampler,
    DbSample,
    KafkaGroup,
    LagCheck,
    WriteCheck,
    check_database,
    consumer_lag,
    database_writes,
    sample_database,
)
from app.integrations.tls import ClientCertificateError, client_context
from app.notifications.message import build_test_email, connection_test_card, valid_recipients
from app.notifications.senders import DeliveryError, EmailSender, SmtpSettings, safe_text

TEST_TIMEOUT_SECONDS = 8.0
# How far back a Loki test looks for a line the selector matches: long enough that an app
# that is only quiet for a while still passes, short enough to stay one cheap query.
LOKI_TEST_LOOKBACK = timedelta(hours=24)
DEFAULT_PORTS = {
    "Oracle": 1521,
    "SQL Server": 1433,
    "PostgreSQL": 5432,
    "Fabric": 1433,
    "MySQL": 3306,
}


@dataclass(frozen=True)
class ConnectionResult:
    ok: bool
    detail: str
    latency_ms: int


# (host, port) -> the first bytes the server sent (its banner), or raises OSError.
TcpProbe = Callable[[str, int], Awaitable[bytes]]


async def tcp_banner(host: str, port: int) -> bytes:
    reader, writer = await asyncio.wait_for(
        asyncio.open_connection(host, port), TEST_TIMEOUT_SECONDS
    )
    try:
        try:
            return await asyncio.wait_for(reader.read(256), 2.0)
        except TimeoutError:
            return b""  # databases and Kafka don't greet first
    finally:
        writer.close()


class ConnectionTester:
    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        tcp: TcpProbe = tcp_banner,
        resolve: Callable[[str], str | None] = check_resolved,
        database: DatabaseCheck = check_database,
        lag: LagCheck = consumer_lag,
        writes: WriteCheck = database_writes,
        sampler: DatabaseSampler = sample_database,
        smtp: EmailSender | None = None,
    ) -> None:
        self._smtp = smtp or EmailSender(resolve=resolve, timeout=TEST_TIMEOUT_SECONDS)
        self._transport = transport
        self._tcp = tcp
        self._resolve = resolve
        self._database_check = database
        self._lag = lag
        self._writes = writes
        self._sampler = sampler

    async def probe_database(
        self, values: Mapping[str, Any], secrets: Mapping[str, str]
    ) -> tuple[ConnectionResult, DbSample | None]:
        """One probe of a database box: signed in read-only and timed when its engine is
        sampled and it has its user; otherwise (or when the engine's driver can't be loaded) the
        same port check as Test connection, with no sample (the box is not `deep`)."""
        engine = str(values.get("engine"))
        username, password = str(values.get("username") or ""), secrets.get("password", "")
        if engine not in SAMPLE_ENGINES or not (username and password and values.get("host")):
            return await self.test("database", values, secrets), None
        started = time.monotonic()
        sample: DbSample | None = None
        try:
            sample = await asyncio.wait_for(
                self._sample(values, username, password), TEST_TIMEOUT_SECONDS + 1
            )
            ok = True
            detail = (
                f"Signed in as {username} (read-only) · sign-in {sample.connect_ms} ms, "
                f"query {sample.query_ms} ms"
            )
        except ImportError:
            return await self.test("database", values, secrets), None
        except TimeoutError:
            ok, detail = False, f"No answer within {TEST_TIMEOUT_SECONDS:.0f} s"
        except _RefusedError as refused:
            ok, detail = False, str(refused)
        except Exception as exc:  # the driver's own errors: refused, unknown host, ...
            ok, detail = False, f"{engine} refused {username}: {_short(exc)}"
        result = ConnectionResult(ok, detail[:300], int((time.monotonic() - started) * 1000))
        return result, sample

    async def _sample(self, values: Mapping[str, Any], username: str, password: str) -> DbSample:
        engine = str(values.get("engine"))
        port = int(values.get("port") or DEFAULT_PORTS.get(engine, 0))
        if not port:
            raise _RefusedError("Fill in the port")
        host = str(values["host"])
        await self._check(host)
        login = DatabaseLogin(
            engine, host, port, str(values.get("database") or ""), username, password
        )
        return await self._sampler(login, TEST_TIMEOUT_SECONDS)

    async def database_writes(
        self, values: Mapping[str, Any], secrets: Mapping[str, str]
    ) -> list[str] | None:
        """What a database box's read-only user could change, empty when it can only read; None
        when it can't be checked (another engine, or no user on the box). Story S-01. Raises
        when the check fails, or the address isn't allowed."""
        engine = str(values.get("engine"))
        username, password = str(values.get("username") or ""), secrets.get("password", "")
        host = str(values.get("host") or "")
        if engine not in DEEP_ENGINES or not (username and password and host):
            return None
        port = int(values.get("port") or DEFAULT_PORTS.get(engine, 0))
        await self._check(host)
        login = DatabaseLogin(
            engine, host, port, str(values.get("database") or ""), username, password
        )
        return await asyncio.wait_for(
            self._writes(login, TEST_TIMEOUT_SECONDS), TEST_TIMEOUT_SECONDS + 1
        )

    async def test(
        self, type_key: str, values: Mapping[str, Any], secrets: Mapping[str, str]
    ) -> ConnectionResult:
        started = time.monotonic()
        handler = getattr(self, f"_{type_key}", None)
        if handler is None:
            return ConnectionResult(False, "This kind of component has no connection to test", 0)
        try:
            ok, detail = await asyncio.wait_for(
                handler(dict(values), dict(secrets)), TEST_TIMEOUT_SECONDS + 1
            )
        except TimeoutError:
            ok, detail = False, f"No answer within {TEST_TIMEOUT_SECONDS:.0f} s"
        except _RefusedError as refused:
            ok, detail = False, str(refused)
        except httpx.HTTPError as exc:
            ok, detail = False, f"Couldn't connect: {_plain(exc)}"
        except httpx.InvalidURL as exc:
            ok, detail = False, f"Not a valid address: {exc}"
        except OSError as exc:
            ok, detail = False, f"Couldn't connect: {exc.strerror or type(exc).__name__}"
        return ConnectionResult(ok, detail[:300], int((time.monotonic() - started) * 1000))

    # --- helpers ---

    async def _check(self, url_or_host: str) -> str:
        if "://" in url_or_host:
            # The rules a saved map is held to (https unless allow-listed, no credentials in
            # the address), so a test never passes for an address that can't be saved.
            refused = check_url(url_or_host)
            if refused:
                raise _RefusedError(refused)
        host = urlsplit(url_or_host).hostname if "://" in url_or_host else url_or_host
        if not host:
            raise _RefusedError(f"{url_or_host}: no host")
        problem = await asyncio.to_thread(self._resolve, host)
        if problem:
            raise _RefusedError(problem)
        return host

    async def _http(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        verify: ssl.SSLContext | bool = True,
        **kwargs: Any,
    ) -> httpx.Response:
        await self._check(url)
        async with httpx.AsyncClient(
            timeout=TEST_TIMEOUT_SECONDS,
            transport=self._transport,
            follow_redirects=False,
            verify=verify,
        ) as client:
            return await client.request(method, url, headers=headers, **kwargs)

    async def _port(self, host: str, port: int, *, expect: bytes | None = None) -> tuple[bool, str]:
        await self._check(host)
        banner = await self._tcp(host, port)
        if expect is not None and not banner.startswith(expect):
            return False, f"{host}:{port} answered, but not as expected ({banner[:40]!r})"
        return (
            True,
            f"{host}:{port} is reachable · the credentials are checked when Aegis first uses them",
        )

    # --- one per type ---

    async def _loki(self, values: dict[str, Any], secrets: dict[str, str]) -> tuple[bool, str]:
        """Logs in and reads the newest log line the selector matches, the way the signals
        service will read them. Only Loki's query API is used, never /ready: a gateway in front
        of Loki often serves only /loki/api/* and sends anything else to a login page. The
        credentials given are sent with every request, so wrong ones fail on Loki's 401/403. It
        passes only when the selector found a line in the last LOKI_TEST_LOOKBACK, because Loki
        answers a selector that matches nothing (a typo, a quiet app) with the same empty 200."""
        url = str(values["url"]).rstrip("/")
        headers = {}
        if values.get("tenant"):
            headers["X-Scope-OrgID"] = str(values["tenant"])
        auth = None
        login = str(values.get("auth") or "")
        if login == "Bearer token":
            headers["Authorization"] = f"Bearer {secrets.get('token', '')}"
        elif login == "Basic":
            auth = (str(values.get("username", "")), secrets.get("password", ""))
        else:
            login = ""
        selector = str(values["selector"])
        now = datetime.now(UTC)
        window = {
            "start": str(int((now - LOKI_TEST_LOOKBACK).timestamp() * 1e9)),
            "end": str(int(now.timestamp() * 1e9)),
        }

        async def get(path: str, params: dict[str, str]) -> tuple[httpx.Response, Any]:
            answer = await self._http(
                "GET", f"{url}{path}", headers=headers, auth=auth, params=params
            )
            return answer, _loki_data(answer)

        labels, known = await get("/loki/api/v1/labels", window)
        refused = _loki_refused(labels, known, list, login)
        if refused:
            return False, refused
        found, data = await get(
            "/loki/api/v1/query_range",
            {"query": selector, "limit": "1", "direction": "backward", **window},
        )
        if found.status_code == 400:
            return False, f"Loki refused the selector: {' '.join(found.text.split())[:160]}"
        refused = _loki_refused(found, data, dict, login)
        if refused:
            return False, refused
        if data.get("resultType") != "streams":
            return False, (
                f"The selector is a metric query (Loki returned {data.get('resultType')!r}): "
                'use a log selector such as {job="my-app"}'
            )
        streams = data.get("result")
        if not isinstance(streams, list):
            return False, _NOT_LOKI
        if not streams:
            names = [str(name) for name in known if not str(name).startswith("__")]
            return False, await _loki_nothing_matched(selector, names, window, get)
        try:
            newest = streams[0]
            stream = {str(k): str(v) for k, v in dict(newest.get("stream") or {}).items()}
            age = (now.timestamp() * 1e9 - int(newest["values"][0][0])) / 1e9
        except (AttributeError, KeyError, IndexError, TypeError, ValueError):
            return False, _NOT_LOKI
        signed_in = "Logged in" if login else "Connected (no login)"
        return True, (
            f"{signed_in} · the newest matching line is {_ago(age)} old · {_loki_labels(stream)}"
        )

    async def _llm(self, values: dict[str, Any], secrets: dict[str, str]) -> tuple[bool, str]:
        url = str(values["url"]).rstrip("/")
        headers = {"Content-Type": "application/json"}
        key = secrets.get("api_key")
        # A fixed prompt with no data in it. No temperature or token cap: OpenAI's reasoning
        # models refuse both as other servers name them.
        body: dict[str, Any] = {
            "model": values["model"],
            "messages": [{"role": "user", "content": "Reply with the word OK."}],
        }
        if values.get("kind") == "Azure OpenAI":
            if key:
                headers["api-key"] = key
            endpoint = f"{url}/chat/completions?api-version=2024-06-01"
        elif values.get("kind") == "Anthropic":
            headers["anthropic-version"] = "2023-06-01"
            if key:
                headers["x-api-key"] = key
            endpoint = f"{url}/messages"
            body["max_tokens"] = 16  # required by Anthropic
        else:
            if key:
                headers["Authorization"] = f"Bearer {key}"
            endpoint = f"{url}/chat/completions"
        answer = await self._http("POST", endpoint, headers=headers, json=body)
        message = provider_error(answer, key)
        said = f": {message}" if message else ""
        if answer.status_code in (401, 403):
            return False, f"The provider refused the API key (HTTP {answer.status_code}){said}"
        if answer.status_code == 404:
            return False, f"No model {values['model']!r} at this address (HTTP 404){said}"
        if answer.status_code != 200:
            return False, f"The provider answered HTTP {answer.status_code}{said}"
        return True, f"{values['model']} answered"

    async def _actions(self, values: dict[str, Any], secrets: dict[str, str]) -> tuple[bool, str]:
        # The action contract has no health route, and only the executor's ProductClient calls
        # action routes (a test guards that): so this asks the base address only, with the
        # endpoint's own API key or client certificate, which proves it is there and lets
        # Aegis in. Signed calls are checked on the first action.
        headers: dict[str, str] = {}
        verify: ssl.SSLContext | bool = True
        if values.get("auth") == "Signed token + API key":
            headers[str(values.get("api_key_header") or "X-API-Key")] = secrets.get("api_key", "")
        if values.get("auth") == "Mutual TLS":
            try:
                verify = client_context(secrets.get("client_cert", ""))
            except ClientCertificateError as exc:
                raise _RefusedError(str(exc)) from exc
        answer = await self._http(
            "GET", str(values["url"]).rstrip("/") + "/", headers=headers, verify=verify
        )
        if answer.status_code in (401, 403):
            return False, f"The endpoint refused Aegis's credentials (HTTP {answer.status_code})"
        if answer.status_code >= 500:
            return False, f"The endpoint answered HTTP {answer.status_code}"
        return (
            True,
            f"Reachable (HTTP {answer.status_code}) · signed calls are checked on the first action",
        )

    async def _grafana(self, values: dict[str, Any], secrets: dict[str, str]) -> tuple[bool, str]:
        headers = {"Authorization": f"Bearer {secrets['token']}"} if secrets.get("token") else {}
        health = await self._http(
            "GET", f"{str(values['url']).rstrip('/')}/api/health", headers=headers
        )
        if health.status_code != 200:
            return False, f"Grafana answered HTTP {health.status_code}"
        return True, f"Healthy · Grafana {health.json().get('version', '')}".rstrip(" ·")

    async def _teams(self, values: dict[str, Any], secrets: dict[str, str]) -> tuple[bool, str]:
        webhook = secrets.get("webhook", "")
        if not webhook.startswith("https://"):
            raise _RefusedError("The webhook URL must start with https://")
        posted = await self._http("POST", webhook, json=connection_test_card())
        if not 200 <= posted.status_code < 300:
            return False, f"Teams refused the test card (HTTP {posted.status_code})"
        return True, "Test card posted"

    async def _ticketing(self, values: dict[str, Any], secrets: dict[str, str]) -> tuple[bool, str]:
        url = str(values["url"]).rstrip("/")
        auth = (str(values["user"]), secrets.get("token", ""))
        path = (
            "/rest/api/3/myself"
            if values.get("kind") == "Jira"
            else "/api/now/table/sys_user?sysparm_limit=1"
        )
        answer = await self._http(
            "GET", f"{url}{path}", auth=auth, headers={"Accept": "application/json"}
        )
        if answer.status_code in (401, 403):
            return (
                False,
                f"{values.get('kind')} refused the credentials (HTTP {answer.status_code})",
            )
        if answer.status_code != 200:
            return False, f"{values.get('kind')} answered HTTP {answer.status_code}"
        return True, f"Signed in to {values.get('kind')}"

    async def _answers(self, url: object, what: str) -> tuple[bool, str]:
        """A monitored address answers: anything under 400, redirects included."""
        if not url:
            raise _RefusedError(f"Fill in the {what} to test it")
        answer = await self._http("GET", str(url))
        if answer.status_code >= 400:
            return False, f"The {what} answered HTTP {answer.status_code}"
        return True, f"The {what} answered HTTP {answer.status_code}"

    async def _saas(self, values: dict[str, Any], secrets: dict[str, str]) -> tuple[bool, str]:
        return await self._answers(values.get("status_url"), "status page")

    async def _frontend(self, values: dict[str, Any], secrets: dict[str, str]) -> tuple[bool, str]:
        return await self._answers(values.get("url"), "address")

    async def _backend(self, values: dict[str, Any], secrets: dict[str, str]) -> tuple[bool, str]:
        return await self._answers(values.get("health_url"), "health URL")

    async def _app(self, values: dict[str, Any], secrets: dict[str, str]) -> tuple[bool, str]:
        return await self._answers(values.get("health_url"), "health URL")

    async def _email(self, values: dict[str, Any], secrets: dict[str, str]) -> tuple[bool, str]:
        recipients = valid_recipients(values.get("recipients"))
        if not recipients:
            # No To address yet: all there is to check is the port.
            if values.get("security") == "TLS":
                return await self._port(str(values["host"]), int(values["port"]))
            return await self._port(str(values["host"]), int(values["port"]), expect=b"220")
        sender = str(values.get("sender") or "")
        if not sender:
            raise _RefusedError("Fill in the From address")
        try:
            settings = SmtpSettings.of(values, secrets)
            message = build_test_email(sender=settings.sender, recipients=settings.recipients)
            await self._smtp.send(settings, message)
        except DeliveryError as exc:
            return False, safe_text(str(exc), [secrets.get("password", "")])
        who = ", ".join(settings.recipients)
        signed = f" (signed in as {settings.username})" if settings.username else ""
        return True, f"Test message sent to {who}{signed}"

    async def _database(self, values: dict[str, Any], secrets: dict[str, str]) -> tuple[bool, str]:
        engine = str(values.get("engine"))
        port = int(values.get("port") or DEFAULT_PORTS.get(engine, 0))
        if not port:
            raise _RefusedError("Fill in the port")
        host = str(values["host"])
        username, password = str(values.get("username") or ""), secrets.get("password", "")
        if engine not in SAMPLE_ENGINES or not (username and password):
            # No read-only check for this engine, or no read-only user given (story M-10).
            return await self._port(host, port)
        await self._check(host)
        login = DatabaseLogin(
            engine, host, port, str(values.get("database") or ""), username, password
        )
        if engine not in DEEP_ENGINES:
            # MySQL and SQL Server: the probe's sign-in and `SELECT 1`; no driver, no check.
            try:
                found = await self._sampler(login, TEST_TIMEOUT_SECONDS)
            except ImportError:
                return await self._port(host, port)
            except TimeoutError:
                raise
            except Exception as exc:
                return False, f"{engine} refused {username}: {_short(exc)}"
            first = f"Signed in as {username} (read-only) · query {found.query_ms} ms"
            return True, f"{first} · {_connection_use(engine, found)}"
        started = time.monotonic()
        try:
            version = await self._database_check(login, TEST_TIMEOUT_SECONDS)
        except TimeoutError:
            raise
        except Exception as exc:
            return False, f"{engine} refused {username}: {_short(exc)}"
        first = f"Signed in as {username} (read-only) · {version}"
        # The sign-in worked; reading the connections is a bonus that never fails the test, so
        # it gets only what is left of the test's own time.
        left = TEST_TIMEOUT_SECONDS - (time.monotonic() - started)
        try:
            found = await asyncio.wait_for(self._sampler(login, max(left, 0.1)), max(left, 0.1))
        except Exception:  # including a timeout or a driver that can't load
            return True, f"{first} · connection use couldn't be checked"
        return True, f"{first} · {_connection_use(engine, found)}"

    async def _bus(self, values: dict[str, Any], secrets: dict[str, str]) -> tuple[bool, str]:
        brokers = [str(b) for b in values["brokers"]]
        host, _, port = brokers[0].rpartition(":")
        group = str(values.get("consumer_group") or "")
        if not group:
            return await self._port(host or brokers[0], int(port) if port.isdigit() else 9092)
        await self._check(host or brokers[0])
        kafka = KafkaGroup(
            brokers,
            group,
            str(values.get("security") or "Plaintext"),
            str(values.get("username") or ""),
            secrets.get("password", ""),
        )
        try:
            lag = await self._lag(kafka, TEST_TIMEOUT_SECONDS)
        except TimeoutError:
            raise
        except Exception as exc:
            return False, f"Couldn't read {group}'s offsets: {_short(exc)}"
        limit = int(float(values.get("max_lag") or 0))
        if limit and lag > limit:
            return False, f"{group} is {lag:,} messages behind (more than {limit:,})"
        return True, f"{group} is {lag:,} messages behind"

    async def _sftp(self, values: dict[str, Any], secrets: dict[str, str]) -> tuple[bool, str]:
        return await self._port(str(values["host"]), int(values.get("port") or 22), expect=b"SSH-")


class _RefusedError(Exception):
    """The test was not run: the address or settings aren't allowed."""


_NOT_LOKI = "The address answered, but not like Loki's API: is it a login page or another app?"
# The label names a selector matches on: {job="x", env=~"dev|qa"} -> job, env.
_LOKI_MATCHER = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*(?:=~|!~|!=|=)")
# Labels that say which app a line came from, shown first when a test passes.
_LOKI_NAMING_LABELS = ("job", "service_name", "service", "app", "env", "host")


def _loki_data(answer: httpx.Response) -> Any:
    """The `data` of a successful Loki API answer, or None when it isn't one (a login page,
    a proxy's error page, another app's JSON)."""
    if answer.status_code != 200:
        return None
    try:
        payload = answer.json()
    except ValueError:
        return None
    if not isinstance(payload, dict) or payload.get("status") != "success":
        return None
    return payload.get("data")


def _loki_refused(answer: httpx.Response, data: Any, shape: type, login: str) -> str | None:
    """Why a Loki API answer can't be used, or None when it can."""
    status = answer.status_code
    if status in (401, 403):
        if not login:
            asks = answer.headers.get("WWW-Authenticate", "").split(" ")[0].lower()
            wanted = {"basic": "Basic (username and password)", "bearer": "Bearer token"}.get(
                asks, "a login"
            )
            return f"This Loki needs a login (HTTP {status}): choose {wanted} and fill it in"
        given = {"Basic": "username and password"}.get(login, "token")
        return f"Loki refused the credentials (HTTP {status}): check the {given} and the tenant"
    if 300 <= status < 400:
        where = answer.headers.get("location") or "another page"
        return (
            f"The address sent Aegis to {where[:80]} instead of answering (HTTP {status}): "
            "check it is Loki's address, including any gateway path"
        )
    if status == 404:
        return (
            "Loki's API isn't at this address (HTTP 404): check the URL, including any "
            "gateway path before /loki/api"
        )
    if status != 200:
        return f"Loki answered HTTP {status}: {' '.join(answer.text.split())[:120]}"
    if not isinstance(data, shape):
        return _NOT_LOKI
    return None


LokiGet = Callable[[str, dict[str, str]], Awaitable[tuple[httpx.Response, Any]]]


async def _loki_nothing_matched(
    selector: str, known: list[str], window: dict[str, str], get: LokiGet
) -> str:
    """Why the selector found nothing, with what Loki does know so a typo is easy to spot."""
    hours = int(LOKI_TEST_LOOKBACK.total_seconds() // 3600)
    said = f"The selector matched no logs in the last {hours} hours"
    inside = selector[selector.find("{") + 1 : selector.find("}")] if "{" in selector else ""
    for name in _LOKI_MATCHER.findall(inside):
        if name not in known:
            return f"{said}. Loki has no label '{name}'; it knows: {_listed(known)}"
    for name in _LOKI_MATCHER.findall(inside)[:1]:
        answer, values = await get(f"/loki/api/v1/label/{name}/values", window)
        if answer.status_code == 200 and isinstance(values, list) and values:
            return f"{said}. Values Loki knows for {name}: {_listed([str(v) for v in values])}"
    return f"{said}. Labels Loki knows: {_listed(known)}"


def _listed(names: list[str], room: int = 180) -> str:
    """Names, comma separated, cut to fit the one-sentence answer."""
    shown: list[str] = []
    for name in names:
        if len(", ".join([*shown, name])) > room:
            return ", ".join(shown) + ", …"
        shown.append(name)
    return ", ".join(shown) or "none"


def _loki_labels(stream: Mapping[str, str], most: int = 5) -> str:
    """A line's stream labels, the ones that name the app first: {job="x", env="dev", …}."""
    names = [n for n in _LOKI_NAMING_LABELS if n in stream]
    names += sorted(n for n in stream if n not in names)
    shown = ", ".join(f'{n}="{stream[n][:40]}"' for n in names[:most])
    return "{" + shown + (", …" if len(names) > most else "") + "}"


def _ago(seconds: float) -> str:
    seconds = max(seconds, 0)
    if seconds < 90:
        return f"{seconds:.0f} s"
    if seconds < 5400:
        return f"{seconds / 60:.0f} min"
    return f"{seconds / 3600:.1f} h"


def _connection_use(engine: str, found: DbSample) -> str:
    """The connections in use against the limit, or why they can't be read and what to grant."""
    if found.sessions_used is None or found.sessions_max is None:
        return unreadable_detail(engine)
    return f"connections {found.sessions_used} of {found.sessions_max}"


def _short(exc: Exception) -> str:
    """A driver's error in one short line; it never holds a password."""
    text = " ".join(str(exc).split()) or type(exc).__name__
    return text[:160]


def _plain(exc: httpx.HTTPError) -> str:
    if isinstance(exc, httpx.ConnectTimeout | httpx.ReadTimeout):
        return "timed out"
    if isinstance(exc, httpx.ConnectError):
        return "connection refused or name not found"
    return type(exc).__name__
